#include "backend.h"

#include <QCoreApplication>
#include <QDir>
#include <QFileInfo>
#include <QJsonDocument>
#include <QJsonObject>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QProcessEnvironment>
#include <QStandardPaths>
#include <QTimer>
#include <QUrl>

namespace {
// First plan load after a cold start reads the study universe; 90 seconds is
// generous headroom over that, and short enough that a dead backend fails
// visibly instead of spinning forever.
constexpr int kDeadlineMs = 90'000;
constexpr int kPollMs = 700;

bool looksLikeCheckout(const QString &path) {
    return QFileInfo::exists(path + "/backend/app/main.py")
        && QFileInfo::exists(path + "/frontend-native/index.html");
}

QStringList rootCandidates() {
    QStringList candidates;
    if (const QString env = qEnvironmentVariable("TRADING_SUITE_ROOT"); !env.isEmpty())
        candidates << env;
    // Installed onto PATH by way of ~/.local/bin: the checkout this app was
    // built from is the everyday answer on this machine.
    candidates << QDir::homePath() + "/Projects/trading-suite";
    // Developers' builds: <root>/linux/build/<name> and any cwd inside the repo.
    QDir dir = QFileInfo(QCoreApplication::applicationDirPath()).absoluteDir();
    for (int i = 0; i < 5 && !dir.isRoot(); ++i) {
        candidates << dir.path();
        dir.cdUp();
    }
    dir = QDir::current();
    for (int i = 0; i < 5 && !dir.isRoot(); ++i) {
        candidates << dir.path();
        dir.cdUp();
    }
    return candidates;
}
} // namespace

Backend::Backend(QObject *parent)
    : QObject(parent), m_network(new QNetworkAccessManager(this)) {
    m_python.setProcessChannelMode(QProcess::MergedChannels);
    m_core.setProcessChannelMode(QProcess::MergedChannels);
    connect(&m_python, &QProcess::readyRead, this, &Backend::noteProcessOutput);
    connect(&m_core, &QProcess::readyRead, this, &Backend::noteProcessOutput);
}

Backend::~Backend() {
    stopSpawned();
}

QString Backend::findRoot(const QStringList &candidates) {
    for (const QString &candidate : candidates) {
        const QString clean = QDir::cleanPath(candidate);
        if (looksLikeCheckout(clean))
            return clean;
    }
    return {};
}

QString Backend::resolveRoot() const {
    if (!m_rootOverride.isEmpty())
        return looksLikeCheckout(m_rootOverride) ? m_rootOverride : QString();
    return findRoot(rootCandidates());
}

void Backend::start() {
    m_deadline.start();
    m_spawnTried = false;
    setReady(false);
    setDetail(QString());
    setState(QStringLiteral("checking"));
    poll();
}

void Backend::checkOnce() {
    QNetworkRequest request{QUrl(m_url + "/healthz")};
    request.setTransferTimeout(3000);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply] { onHealthReply(reply, true); });
}

void Backend::poll() {
    QNetworkRequest request{QUrl(m_url + "/healthz")};
    request.setTransferTimeout(1500);
    QNetworkReply *reply = m_network->get(request);
    connect(reply, &QNetworkReply::finished, this, [this, reply] { onHealthReply(reply, false); });
}

void Backend::onHealthReply(QNetworkReply *reply, bool checkOnly) {
    reply->deleteLater();
    const int status = reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
    bool pythonUp = false;
    if (reply->error() == QNetworkReply::NoError && status == 200) {
        const QJsonObject body = QJsonDocument::fromJson(reply->readAll()).object();
        pythonUp = body.value("python").toBool();
    }

    if (checkOnly) {
        if (!pythonUp)
            setDetail(tr("No Trading Suite answering at %1").arg(m_url));
        emit checkFinished(pythonUp);
        return;
    }

    if (pythonUp) {
        setReady(true);
        setState(QStringLiteral("ready"));
        return;
    }
    if (m_state == QStringLiteral("failed"))
        return;
    if (m_deadline.elapsed() > kDeadlineMs) {
        QString message = tr("Timed out waiting for Trading Suite at %1").arg(m_url);
        const QString tail = m_processLog.trimmed();
        if (!tail.isEmpty())
            message += "\n" + tail.section('\n', -2);
        fail(message);
        return;
    }
    if (!m_spawnTried) {
        // Nothing answered, or only half the stack did. Spawning over a port
        // that is already taken makes the newcomer exit at once, so starting
        // both unconditionally is safe and much simpler than probing ports.
        m_spawnTried = true;
        if (!spawnServers())
            return; // spawnServers already reported why
    }
    setState(QStringLiteral("starting"));
    schedulePoll();
}

void Backend::schedulePoll() {
    QTimer::singleShot(kPollMs, this, &Backend::poll);
}

bool Backend::spawnServers() {
    const QString root = resolveRoot();
    if (root.isEmpty()) {
        fail(tr("No Trading Suite checkout found. Set TRADING_SUITE_ROOT."));
        return false;
    }
    const QString python = root + "/backend/.venv/bin/python";
    if (!QFileInfo::exists(python)) {
        fail(tr("Backend environment missing: %1").arg(python));
        return false;
    }
    const QString core = root + "/core/target/release/trading-core";
    if (!QFileInfo::exists(core)) {
        fail(tr("Rust core not built. Run ./trading-suite build in %1").arg(root));
        return false;
    }

    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    env.insert("RUST_CORE_URL", m_url);

    m_python.setWorkingDirectory(root + "/backend");
    m_python.setProcessEnvironment(env);
    m_python.start(python, {QStringLiteral("-m"), QStringLiteral("uvicorn"), QStringLiteral("app.main:app"),
                             QStringLiteral("--host"), QStringLiteral("127.0.0.1"), QStringLiteral("--port"),
                             QStringLiteral("8000"), QStringLiteral("--app-dir"), root + "/backend"});

    QProcessEnvironment coreEnv = QProcessEnvironment::systemEnvironment();
    coreEnv.insert("FRONTEND_DIR", root + "/frontend-native");
    coreEnv.insert("CACHE_DB", root + "/backend/data/cache/cache.db");
    coreEnv.insert("PYTHON_API", QStringLiteral("http://127.0.0.1:8000"));
    coreEnv.insert("BIND", QStringLiteral("127.0.0.1"));
    coreEnv.insert("PORT", QStringLiteral("5173"));

    m_core.setWorkingDirectory(root);
    m_core.setProcessEnvironment(coreEnv);
    m_core.start(core);

    m_spawnedByUs = true;
    setDetail(root);
    return true;
}

void Backend::stopSpawned() {
    if (!m_spawnedByUs)
        return;
    m_spawnedByUs = false;
    for (QProcess *process : {&m_core, &m_python}) {
        if (process->state() != QProcess::NotRunning) {
            process->terminate();
            // On the quit path there is no event loop left to wait politely
            // in; a short grace period, then the kill the OS expects.
            if (!process->waitForFinished(1500))
                process->kill();
        }
    }
}

void Backend::noteProcessOutput() {
    const QString text = QString::fromUtf8(m_python.readAllStandardOutput() + m_core.readAllStandardOutput());
    m_processLog += text;
    if (m_processLog.size() > 4000)
        m_processLog = m_processLog.right(4000);
}

void Backend::setState(const QString &state) {
    if (m_state == state)
        return;
    m_state = state;
    emit stateChanged();
}

void Backend::setDetail(const QString &detail) {
    if (m_detail == detail)
        return;
    m_detail = detail;
    emit detailChanged();
}

void Backend::setReady(bool ready) {
    if (m_ready == ready)
        return;
    m_ready = ready;
    emit readyChanged();
}

void Backend::fail(const QString &message) {
    setDetail(message);
    setState(QStringLiteral("failed"));
}

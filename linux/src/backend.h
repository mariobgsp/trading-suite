#pragma once

#include <QElapsedTimer>
#include <QObject>
#include <QProcess>
#include <QString>
#include <QStringList>

class QNetworkAccessManager;
class QNetworkReply;

// Owns the path from "no window yet" to "the desk is on screen": it checks
// whether the Rust core and the Python backend are already answering (for
// example started from a terminal), and only spawns the ones it cannot reach.
// Servers this app started are stopped with it; servers it merely found are
// left running.
class Backend : public QObject {
    Q_OBJECT
    Q_PROPERTY(QString state READ state NOTIFY stateChanged)
    Q_PROPERTY(QString detail READ detail NOTIFY detailChanged)
    Q_PROPERTY(QString url READ url NOTIFY urlChanged)
    Q_PROPERTY(bool ready READ ready NOTIFY readyChanged)

public:
    explicit Backend(QObject *parent = nullptr);
    ~Backend() override;

    QString state() const { return m_state; }
    QString detail() const { return m_detail; }
    QString url() const { return m_url; }
    bool ready() const { return m_ready; }

    Q_INVOKABLE void start();
    Q_INVOKABLE void stopSpawned();

    // One health probe, for the command line. Emits checkFinished.
    void checkOnce();

    // Test seams: where the checkout and the servers are.
    void setRootOverride(const QString &root) { m_rootOverride = root; }
    void setBaseUrlOverride(const QString &url) { m_url = url; }

    // The first candidate that looks like a trading-suite checkout: a
    // backend with app/main.py and a frontend with index.html.
    static QString findRoot(const QStringList &candidates);

signals:
    void stateChanged();
    void detailChanged();
    void urlChanged();
    void readyChanged();
    void checkFinished(bool ok);

private:
    void poll();
    void onHealthReply(QNetworkReply *reply, bool checkOnly);
    bool spawnServers();
    void setState(const QString &state);
    void setDetail(const QString &detail);
    void setReady(bool ready);
    void fail(const QString &message);
    void schedulePoll();
    QString resolveRoot() const;
    void noteProcessOutput();

    QString m_state = QStringLiteral("checking");
    QString m_detail;
    QString m_url = QStringLiteral("http://127.0.0.1:5173");
    bool m_ready = false;
    QNetworkAccessManager *m_network;
    QProcess m_python;
    QProcess m_core;
    bool m_spawnedByUs = false;
    bool m_spawnTried = false;
    QString m_rootOverride;
    QElapsedTimer m_deadline;
    QString m_processLog;
};

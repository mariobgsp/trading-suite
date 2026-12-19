// trading-suite-linux — one line on what it does.

#include <QEventLoop>
#include <QGuiApplication>
#include <QIcon>
#include <QJsonDocument>
#include <QJsonObject>
#include <QKeySequence>
#include <QQmlApplicationEngine>
#include <QQmlContext>
#include <QQuickStyle>
#include <QQuickWindow>
#include <QTimer>
#include <QUrl>

#include "backend.h"
#include "theme.h"
#include "translator.h"

int main(int argc, char *argv[]) {
    // Commands that need no window decide that before QGuiApplication would
    // abort on a missing display: help and version print and leave, check
    // runs offscreen against the already-running servers.
    bool checkOnly = false;
    bool jsonOut = false;
    for (int i = 1; i < argc; ++i) {
        const QString arg = QString::fromLocal8Bit(argv[i]);
        if (arg == "--help" || arg == "-h") {
            std::printf("Usage: trading-suite-linux [open]\n"
                        "       trading-suite-linux check [--json]\n\n"
                        "  open        Open the Trading Suite window (default)\n"
                        "  check       Report whether the local servers answer, exit 0 or 1\n"
                        "  --json      With check: one JSON object on stdout\n"
                        "  --version   Print the version\n");
            return 0;
        }
        if (arg == "--version" || arg == "-V") {
            std::printf("trading-suite-linux 0.1.0\n");
            return 0;
        }
        if (arg == "check")
            checkOnly = true;
        if (arg == "--json")
            jsonOut = true;
    }
    if (checkOnly)
        qputenv("QT_QPA_PLATFORM", "offscreen");

    // WebEngine's Chromium GL context must share with Qt Quick's, or the
    // view can come up blank on some drivers.
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QGuiApplication app(argc, argv);
    app.setApplicationName("trading-suite-linux");
    app.setApplicationVersion("0.1.0");

    // Matches the window to trading-suite-linux.desktop, so the compositor (Wayland app_id)
    // and the launcher pick up the installed icon. The compiled-in copy covers
    // a run from build/, and needs qt6-svg's icon engine.
    app.setDesktopFileName("trading-suite-linux");
    app.setWindowIcon(QIcon::fromTheme("trading-suite-linux", QIcon(":/trading-suite-linux.svg")));

    QQuickStyle::setStyle("Material");

    // Installed before anything is translated, and every qsTr() binding is
    // re-evaluated when the Omarchy language changes.
    Translator translator;
    app.installTranslator(&translator);

    Theme theme;
    Backend backend;
    QObject::connect(&app, &QGuiApplication::aboutToQuit, &backend, &Backend::stopSpawned);

    if (checkOnly) {
        QEventLoop loop;
        bool ok = false;
        QObject::connect(&backend, &Backend::checkFinished, &loop, [&ok, &loop](bool answered) {
            ok = answered;
            loop.quit();
        });
        QTimer::singleShot(8000, &loop, &QEventLoop::quit);
        backend.checkOnce();
        loop.exec();
        if (jsonOut) {
            const QJsonObject report{{QStringLiteral("ok"), ok},
                                     {QStringLiteral("url"), backend.url()},
                                     {QStringLiteral("detail"), backend.detail()}};
            std::printf("%s\n", QJsonDocument(report).toJson(QJsonDocument::Compact).constData());
        } else {
            std::printf("%s %s\n", ok ? "ok" : "down", qPrintable(backend.url()));
            if (!backend.detail().isEmpty())
                std::printf("%s\n", qPrintable(backend.detail()));
        }
        return ok ? 0 : 1;
    }

    QQmlApplicationEngine engine;
    QObject::connect(&translator, &Translator::changed, &engine, &QQmlEngine::retranslate);
    engine.rootContext()->setContextProperty("translator", &translator);
    engine.rootContext()->setContextProperty("theme", &theme);
    engine.rootContext()->setContextProperty("backend", &backend);
    engine.load(QUrl("qrc:/Main.qml"));
    if (engine.rootObjects().isEmpty())
        return 1;

    backend.start();

    // `omarchy agent look app` runs the app offscreen with these set, to see
    // the window without a display: size it to OMARCHY_LOOK_SIZE when given,
    // press the keys in OMARCHY_LOOK_KEYS through the window's Shortcuts,
    // save it once it has settled, and quit.
    if (const QString shot = qEnvironmentVariable("OMARCHY_LOOK_SCREENSHOT"); !shot.isEmpty()) {
        const QStringList size = qEnvironmentVariable("OMARCHY_LOOK_SIZE").split('x');
        if (auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst()); window && size.size() == 2)
            window->resize(size[0].toInt(), size[1].toInt());
        const QStringList keys = qEnvironmentVariable("OMARCHY_LOOK_KEYS").split(' ', Qt::SkipEmptyParts);
        for (int i = 0; i < keys.size(); ++i) {
            QTimer::singleShot(800 + i * 300, &app, [&engine, key = QKeySequence(keys[i])] {
                for (QObject *shortcut : engine.rootObjects().constFirst()->findChildren<QObject *>()) {
                    if (qstrcmp(shortcut->metaObject()->className(), "QQuickShortcut") == 0
                        && shortcut->property("enabled").toBool()
                        && QKeySequence(shortcut->property("sequence").toString()) == key) {
                        QMetaObject::invokeMethod(shortcut, "activated");
                        break;
                    }
                }
            });
        }
        const int delay = qEnvironmentVariableIsSet("OMARCHY_LOOK_DELAY_MS") ? qEnvironmentVariableIntValue("OMARCHY_LOOK_DELAY_MS") : 1500;
        QTimer::singleShot(800 + keys.size() * 300 + delay, &app, [&engine, shot] {
            if (auto *window = qobject_cast<QQuickWindow *>(engine.rootObjects().constFirst()))
                window->grabWindow().save(shot);
            QCoreApplication::quit();
        });
    }

    return app.exec();
}

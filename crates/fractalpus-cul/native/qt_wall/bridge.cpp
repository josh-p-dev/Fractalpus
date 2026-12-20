// Synthetic Qt 5 widget fixture. All input goes to widgets owned by this
// process via synchronous Qt events. No system cursor or display access.
#include <QApplication>
#include <QCryptographicHash>
#include <QKeyEvent>
#include <QLabel>
#include <QLineEdit>
#include <QMouseEvent>
#include <QPushButton>
#include <QTemporaryDir>
#include <QtEndian>
#include <array>
#include <memory>

struct Point { int x, y; };
struct Frame { int geometry[4]; quint64 digest; };
struct State { int target, checked, clicks, last, edits; };

struct Fixture {
    QTemporaryDir tmp{".cul-qt-XXXXXX"};
    int argc = 1;
    char name[12] = "cul_native";
    char *argv[2] = {name, nullptr};
    std::unique_ptr<QApplication> app;
    std::array<std::unique_ptr<QWidget>, 4> win;
    QLineEdit *field = nullptr;
    int clicks = 0, last = 0, edits = 0;

    Fixture() {
        if (!tmp.isValid()) qFatal("Cannot make local Qt runtime directory");
        for (auto v : {"DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "QT_SCREEN_SCALE_FACTORS"})
            qunsetenv(v);
        qputenv("XDG_RUNTIME_DIR", tmp.path().toUtf8());
        qputenv("XDG_CACHE_HOME", tmp.path().toUtf8());
        qputenv("QT_QPA_PLATFORM", "offscreen");
        qputenv("QT_SCALE_FACTOR", "1");
        qputenv("QT_AUTO_SCREEN_SCALE_FACTOR", "0");
        qputenv("QT_ACCESSIBILITY", "0");
        app = std::make_unique<QApplication>(argc, argv);
        if (app->platformName() != "offscreen") qFatal("Require offscreen Qt");
        const char *names[] = {"Linux", "Windows", "macOS", "Integration"};
        for (int i = 0; i < 4; ++i) {
            win[i] = std::make_unique<QWidget>(nullptr, Qt::Window | Qt::FramelessWindowHint);
            auto *w = win[i].get();
            w->setGeometry((i % 2 - 1) * 3840, (i / 2) * 2160, 3840, 2160);
            w->setStyleSheet("QWidget { font-size: 42px; } QPushButton:checked { background: #7fddbb; }");
            auto *title = new QLabel(QString("Fixture %1   /   %2   /   Release review").arg(i + 1).arg(names[i]), w);
            title->setGeometry(120, 50, 2100, 120);
            if (!i) {
                field = new QLineEdit(w);
                field->setPlaceholderText("Synthetic operator input");
                field->setGeometry(2350, 50, 1280, 120);
                QObject::connect(field, &QLineEdit::textEdited, [this] { ++edits; });
            }
            for (int j = 0; j < 10; ++j) {
                int id = 901 + i * 10 + j, y = 235 + j * 185;
                auto *row = new QLabel(QString("%1     /     Build B%2     /     Checks passed").arg(names[i]).arg(id), w);
                row->setGeometry(120, y, 2300, 140);
                auto *b = new QPushButton(QString("Review B%1").arg(id), w);
                b->setGeometry(2500, y, 1100, 140);
                b->setObjectName(QString::number(id));
                b->setCheckable(true);
                QObject::connect(b, &QPushButton::clicked, [this, id] { ++clicks; last = id; });
            }
            w->show();
        }
        app->processEvents();
    }
};

// All FFI calls use one owned fixture on its creating thread. The Rust caller
// owns the scheduler, stale/duplicate checks and operator policy.
extern "C" {
Fixture *cul_open() { return new Fixture(); }
void cul_close(Fixture *f) { delete f; }
const char *cul_version() { return qVersion(); }

Point cul_locate(Fixture *f, int i, int id) {
    auto *b = f->win.at(i)->findChild<QPushButton *>(QString::number(id));
    if (!b) return {-1, -1};
    auto p = b->geometry().center();
    return {p.x(), p.y()};
}
State cul_state(Fixture *f, int i, Point p) {
    auto *b = qobject_cast<QPushButton *>(f->win.at(i)->childAt(p.x, p.y));
    int id = b && b->isEnabled() && b->isVisible() ? b->objectName().toInt() : 0;
    return {id, b && b->isChecked(), f->clicks, f->last, f->edits};
}
void cul_click(Fixture *f, int i, Point p) {
    auto *w = f->win.at(i).get();
    auto *b = qobject_cast<QPushButton *>(w->childAt(p.x, p.y));
    if (!b) return;
    QPoint pos(p.x, p.y), local = b->mapFrom(w, pos);
    for (auto type : {QEvent::MouseButtonPress, QEvent::MouseButtonRelease}) {
        auto held = type == QEvent::MouseButtonPress ? Qt::LeftButton : Qt::NoButton;
        QMouseEvent ev(type, local, pos, pos + w->pos(), Qt::LeftButton, held, Qt::NoModifier);
        QApplication::sendEvent(b, &ev);
    }
}
void cul_swap(Fixture *f) {
    for (auto *row : f->win[0]->findChildren<QWidget *>()) {
        if (row->y() == 235 || row->y() == 420) row->move(row->x(), 655 - row->y());
    }
    f->app->processEvents();
}
int cul_operator(Fixture *f) {
    for (auto type : {QEvent::KeyPress, QEvent::KeyRelease}) {
        QKeyEvent key(type, Qt::Key_X, Qt::NoModifier, "x");
        QApplication::sendEvent(f->field, &key);
    }
    return f->field->text() == "x";
}
void cul_updates(Fixture *f, int enabled) {
    for (auto &w : f->win) w->setUpdatesEnabled(enabled != 0);
    if (enabled) f->app->processEvents();
}
Frame cul_frame(Fixture *f, int i) {
    f->app->processEvents();
    auto *w = f->win.at(i).get();
    const auto image = w->grab().toImage();
    auto pixels = QByteArray::fromRawData(reinterpret_cast<const char *>(image.constBits()), image.sizeInBytes());
    auto digest = QCryptographicHash::hash(pixels, QCryptographicHash::Sha256);
    return {{w->x(), w->y(), image.width(), image.height()}, qFromBigEndian<quint64>(digest.constData())};
}
}

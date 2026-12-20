// Only our two test rows receive synthetic Qt events. No global cursor or screen APIs.
#include <QApplication>
#include <QLabel>
#include <QMouseEvent>
#include <QPushButton>
#include <QTemporaryDir>
#include <QImage>
#include <array>
#include <cstring>
#include <memory>

struct Probe { int widget, record, revision, enabled; };
struct Lab {
    QTemporaryDir tmp{".cul-qt-XXXXXX"};
    int argc = 1;
    char name[10] = "cul-proof";
    char *argv[2] = {name, nullptr};
    std::unique_ptr<QApplication> app;
    std::unique_ptr<QWidget> surface;
    std::array<QPushButton *,2> buttons{};
    std::array<QLabel *,2> labels{};
    int effect = 0, revision = 0;

    Lab() {
        if (!tmp.isValid()) qFatal("Need a writable working directory");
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
        surface = std::make_unique<QWidget>(nullptr, Qt::Window | Qt::FramelessWindowHint);
        surface->setGeometry(0,0,3840,2160);
        surface->setStyleSheet("QWidget {font-size: 42px;} QPushButton{background:#376272;color:white; border:2px solid #1f3e47;}");
        for(int i=0;i<2;i++) {
            labels[i]=new QLabel(surface.get());
            buttons[i]=new QPushButton("Review",surface.get());
            buttons[i]->setFocusPolicy(Qt::NoFocus);
            buttons[i]->setObjectName(QString::number(1+i));
            QObject::connect(buttons[i],&QPushButton::clicked,[this,i] {
                // Observable effect reads the currently bound record at event time.
                effect = buttons[i]->property("build").toInt();
            });
        }
        surface->show();
    }
    void layout(int mode) {
        ++revision;
        for(int i=0;i<2;i++) {
            const int pos=mode==1?1-i:i;       // move the entire widget
            const int record=901+(mode==2?1-i:i); // or recycle a stationary widget
            int y=235+pos*185;
            labels[i]->setGeometry(120,y,2300,140);
            labels[i]->setText(QString("Build B%1").arg(record));
            buttons[i]->setProperty("build",record);
            buttons[i]->setGeometry(2500,y,1100,140);
            buttons[i]->setStyleSheet(mode==3?"QPushButton{background:#91384a;}":"");
        }
        effect=0;
        app->processEvents();
    }
    QPushButton *at(int y){return qobject_cast<QPushButton*>(surface->childAt(3049,y));}
};

extern "C" {
Lab *lab_open(){return new Lab();}
void lab_close(Lab *l){delete l;}
void layout(Lab *l,int mode){l->layout(mode);}
Probe probe(Lab *l,int y){
    auto b=l->at(y);
    if(!b)return {0,0,l->revision,0};
    return {b->objectName().toInt(),b->property("build").toInt(),l->revision,
            b->isVisible() && b->isEnabled()};
}
int capture(Lab *l,int y,unsigned char *out){
    auto tile = l->surface->grab(QRect(3049-32,y-32,64,64)).toImage().convertToFormat(QImage::Format_RGBA8888);
    if(tile.width()!=64 || tile.height()!=64)return 0;
    for(int r=0;r<64;r++)std::memcpy(out+r*256,tile.constScanLine(r),256);
    return 1;
}
int issue_in_fixture(Lab *l,int y) {
    l->effect=0;
    auto b=l->at(y);
    if(!b)return 0;
    QPoint pos(3049,y), local=b->mapFrom(l->surface.get(),pos);
    for(auto type:{QEvent::MouseButtonPress,QEvent::MouseButtonRelease}){
        auto held=type==QEvent::MouseButtonPress?Qt::LeftButton:Qt::NoButton;
        QMouseEvent ev(type,local,pos,pos+l->surface->pos(),Qt::LeftButton,held,Qt::NoModifier);
        QApplication::sendEvent(b,&ev);
    }
    return l->effect;
}
}

// Fixture-only object operation. The check and effect run on the same app
// thread without delivering events between them. Ordinary mouse input does
// not offer this operation. A real backend would need its own conditional write.
extern "C" int apply_if_current(Lab *l, int y, int expected, int revision) {
    auto b=l->at(y);
    if(!b || l->revision!=revision || b->property("build").toInt()!=expected
       || !b->isEnabled() || !b->isVisible()) return 0;
    l->effect=expected;
    return expected;
}

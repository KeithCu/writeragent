# WriterAgent - Native UNO test pinning PushButton mouse/action event order.
import threading

from com.sun.star.awt import XActionListener, XMouseListener
import uno
import unohelper

from plugin.testing_runner import native_test


class _Log(unohelper.Base, XMouseListener, XActionListener):
    def __init__(self) -> None:
        self.events: list[str] = []
        self.released = threading.Event()

    def mousePressed(self, e):  # noqa: N802 -- UNO signature
        self.events.append("pressed")

    def mouseReleased(self, e):  # noqa: N802 -- UNO signature
        self.events.append("released")
        self.released.set()

    def actionPerformed(self, e):  # noqa: N802 -- UNO signature
        self.events.append("action")

    def mouseEntered(self, e):  # noqa: N802 -- UNO signature
        pass

    def mouseExited(self, e):  # noqa: N802 -- UNO signature
        pass

    def disposing(self, e):
        pass


@native_test
def test_button_action_precedes_mouse_released(ctx):
    """VCL queues ActionEvent before mouseReleased on a click, and omits it on drag-off."""
    smgr = ctx.getServiceManager()
    dlg_model = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialogModel", ctx)
    dlg_model.Width = 100
    dlg_model.Height = 60

    btn_model = dlg_model.createInstance("com.sun.star.awt.UnoControlButtonModel")
    btn_model.PositionX = 10
    btn_model.PositionY = 10
    btn_model.Width = 60
    btn_model.Height = 20
    btn_model.Label = "Record"
    dlg_model.insertByName("send", btn_model)

    dlg = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialog", ctx)
    dlg.setModel(dlg_model)
    toolkit = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", ctx)
    dlg.createPeer(toolkit, None)
    try:
        dlg.setVisible(True)
        btn = dlg.getControl("send")
        log = _Log()
        btn.addMouseListener(log)
        btn.addActionListener(log)

        def ev(x: int, y: int):
            e = uno.createUnoStruct("com.sun.star.awt.MouseEvent")
            e.Source = btn.getPeer()
            e.X = x
            e.Y = y
            e.Buttons = 1
            e.ClickCount = 1
            return e

        def gesture(up_x: int) -> list[str]:
            log.events.clear()
            log.released.clear()
            toolkit.mousePress(ev(5, 5))
            toolkit.mouseRelease(ev(up_x, 5))
            assert log.released.wait(10), "mouseReleased did not arrive"
            return list(log.events)

        assert gesture(5) == ["pressed", "action", "released"]
        assert gesture(-20) == ["pressed", "released"]
    finally:
        dlg.dispose()

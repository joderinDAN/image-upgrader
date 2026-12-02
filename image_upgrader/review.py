"""Fast review with paired zoom/pan and explicit, per-image confirmation."""
from pathlib import Path

from PIL import ImageQt
from PySide6.QtCore import Qt, Signal,QTimer,QEvent
from PySide6.QtGui import QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (QComboBox,QDialog,QGraphicsScene,QGraphicsView,QHBoxLayout,QLabel,
                              QPushButton,QTextEdit,QVBoxLayout)

from .matching import normalized


class CompareView(QGraphicsView):
    zoomRequested=Signal(float)
    panRequested=Signal(float,float)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setMinimumSize(220,220)
        self.syncing=False
        self.base_scale=1
        for bar in (self.horizontalScrollBar(),self.verticalScrollBar()):
            bar.valueChanged.connect(self.scrolled)

    def load(self, path):
        self.scene().clear()
        self.resetTransform()
        if path and Path(path).is_file():
            try:
                with normalized(Path(path), (4096, 4096)) as image:
                    self.scene().addPixmap(QPixmap.fromImage(ImageQt.ImageQt(image)))
            except (OSError, ValueError) as exc:
                self.scene().addText(f'无法预览：{exc}')
            self.setSceneRect(self.scene().itemsBoundingRect())
            self.fitInView(self.sceneRect(),Qt.AspectRatioMode.KeepAspectRatio)
            self.base_scale=self.transform().m11() or 1

    def zoom(self, factor):
        self.resetTransform()
        self.scale(self.base_scale*factor,self.base_scale*factor)

    def wheelEvent(self, event):
        self.zoomRequested.emit(1.25 if event.angleDelta().y()>0 else .8)
        event.accept()

    def scrolled(self):
        if not self.syncing:
            h,v=self.horizontalScrollBar(),self.verticalScrollBar()
            self.panRequested.emit((h.value()-h.minimum())/max(1,h.maximum()-h.minimum()),
                                   (v.value()-v.minimum())/max(1,v.maximum()-v.minimum()))

    def pan(self,horizontal,vertical):
        self.syncing=True
        for value,bar in ((horizontal,self.horizontalScrollBar()),(vertical,self.verticalScrollBar())):
            bar.setValue(round(bar.minimum()+value*(bar.maximum()-bar.minimum())))
        self.syncing=False


class ReviewDialog(QDialog):
    def __init__(self, items, action, parent=None, tag_mode=False, load_tags=None):
        super().__init__(parent)
        self.items,self.action,self.tag_mode,self.load_tags=items,action,tag_mode,load_tags
        self.position,self.factor=0,1
        self.setWindowTitle('标签快速复核' if tag_mode else '图片快速复核')
        self.resize(1120,820)
        layout=QVBoxLayout(self)
        self.heading=QLabel();self.heading.setWordWrap(True);layout.addWidget(self.heading)
        self.candidates=QComboBox();self.candidates.currentIndexChanged.connect(self.show_candidate);layout.addWidget(self.candidates)
        row=QHBoxLayout()
        self.left,self.right=CompareView(),CompareView()
        self.left.panRequested.connect(self.right.pan);self.right.panRequested.connect(self.left.pan)
        self.left.zoomRequested.connect(self.zoom);self.right.zoomRequested.connect(self.zoom)
        row.addWidget(self.left);row.addWidget(self.right);layout.addLayout(row,1)
        self.info=QLabel();self.info.setWordWrap(True);layout.addWidget(self.info)
        self.editor=QTextEdit();self.editor.setPlaceholderText('标签每行一项；保存即人工确认来源及编辑结果')
        self.editor.installEventFilter(self)
        self.editor.setMaximumHeight(140);self.editor.setVisible(tag_mode);layout.addWidget(self.editor)
        controls=QHBoxLayout()
        entries=[('上一项 [J]',lambda:self.move(-1)),('下一项 [K]',lambda:self.move(1)),
                 ('缩小 [-]',lambda:self.zoom(.8)),('放大 [+]',lambda:self.zoom(1.25)),('适合窗口 [0]',self.fit),
                 ('确认来源并保存标签' if tag_mode else '确认来源并处理 [Enter]',self.confirm),('暂过 [S]',self.skip)]
        for text,callback in entries:
            button=QPushButton(text);button.setAutoDefault(False);button.clicked.connect(callback);controls.addWidget(button)
        layout.addLayout(controls)
        self.shortcuts=[]
        for key,callback in [('J',lambda:self.move(-1)),('K',lambda:self.move(1)),('S',self.skip),
                             ('Left',lambda:self.change_candidate(-1)),('Right',lambda:self.change_candidate(1)),
                             ('+',lambda:self.zoom(1.25)),('=',lambda:self.zoom(1.25)),('-',lambda:self.zoom(.8)),
                             ('0',self.fit),('Return',self.confirm)]:
            shortcut=QShortcut(QKeySequence(key),self)
            # Editing tags must not trigger single-letter navigation or accidental Enter saves.
            shortcut.activated.connect(lambda cb=callback:self.shortcut_action(cb))
            self.shortcuts.append(shortcut)
        self.show_item()

    def showEvent(self,event):
        super().showEvent(event)
        QTimer.singleShot(0,self.fit)

    def eventFilter(self,watched,event):
        if watched is self.editor and event.type() in (QEvent.Type.FocusIn,QEvent.Type.FocusOut):
            for shortcut in getattr(self,'shortcuts',[]):
                shortcut.setEnabled(event.type()==QEvent.Type.FocusOut)
        return super().eventFilter(watched,event)

    def shortcut_action(self, callback):
        if not self.editor.hasFocus():
            callback()

    def show_item(self):
        item=self.items[self.position]
        self.heading.setText(f'{self.position+1}/{len(self.items)} · {item.picture.path.name}\n{item.reason}')
        self.current=[c for c in item.candidates if c.local_path and c.local_path.is_file()]
        self.candidates.blockSignals(True);self.candidates.clear()
        self.candidates.addItems([f'{c.platform} · {c.width}×{c.height} · {c.similarity:g}% · {c.source_url}' for c in self.current])
        self.candidates.blockSignals(False)
        self.left.load(item.picture.path)
        self.editor.setPlainText('\n'.join(t.text for t in getattr(item,'tags',[])))
        self.show_candidate(0)

    def show_candidate(self, index):
        self.tag_ready=not self.tag_mode
        candidate=self.current[index] if 0<=index<len(self.current) else None
        self.right.load(candidate.local_path if candidate else None)
        self.factor=1
        self.left.zoom(1)
        item=self.items[self.position]
        self.info.setText(f'本地 {item.picture.width}×{item.picture.height} {item.picture.format} | '+
                          (f'候选 {candidate.width}×{candidate.height} {candidate.format}\n{candidate.source_url}' if candidate else
                           '没有可用候选：请关闭本窗口后在主界面重新获取。可暂过继续下一项。'))
        if self.tag_mode and candidate and self.load_tags:
            try:
                lines=self.load_tags(item,candidate)
                self.editor.setPlainText('\n'.join(lines))
                self.tag_ready=True
            except Exception as exc:
                self.editor.clear()
                self.info.setText(self.info.text()+'\n来源标签不可用：'+str(exc))

    def zoom(self,multiple):
        self.factor=max(.1,min(32,self.factor*multiple))
        for view in (self.left,self.right):
            view.zoom(self.factor)

    def fit(self):
        for view in (self.left,self.right):
            view.fitInView(view.sceneRect(),Qt.AspectRatioMode.KeepAspectRatio)
            view.base_scale=view.transform().m11() or 1
        self.factor=1

    def change_candidate(self,delta):
        count=self.candidates.count()
        if count:
            self.candidates.setCurrentIndex((self.candidates.currentIndex()+delta)%count)

    def move(self,delta):
        if not self.items:
            self.accept();return
        self.position=(self.position+delta)%len(self.items)
        self.show_item()

    def confirm(self):
        if self.tag_mode and not self.tag_ready:
            self.info.setText('来源标签不可用，请在主界面读取来源标签后再复核；当前项可以暂过')
            return
        index=self.candidates.currentIndex()
        candidate=self.current[index] if 0<=index<len(self.current) else None
        if not candidate:
            self.info.setText('缺少可核对的候选，请重新获取或暂过')
            return
        try:
            self.action(self.items[self.position],candidate,'confirm',self.editor.toPlainText().splitlines())
        except Exception as exc:
            self.info.setText('保存失败，保留当前项：'+str(exc));return
        self.items.pop(self.position)
        self.position=min(self.position,max(0,len(self.items)-1))
        self.move(0)

    def skip(self):
        # A temporary skip deliberately leaves the record in the review queue.
        self.move(1)

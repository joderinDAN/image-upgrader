from PySide6.QtWidgets import QComboBox,QDialog,QHBoxLayout,QLabel,QPushButton,QTextEdit,QVBoxLayout

from .retry import KINDS,RetrySpec
from .efficiency import METRIC_NAMES


def stats_text(data):
    if not data:
        return '尚无运行统计；开始批量任务后实时记录。'
    lines=[f"累计运行 {data['elapsed']:.1f} 秒",f"查询缓存命中率 {data['query_hit_rate']:.0%}",
           '后台计算与网络等待可以重叠，分项秒数不能直接相加。','']
    counts=data.get('counts',{})
    for name,seconds in data.get('seconds',{}).items():
        if not seconds:continue
        lines.append(f"{METRIC_NAMES.get(name,name)}：{seconds:.2f} 秒 / {counts.get(name,0)} 次")
    for name,count in counts.items():
        if count and not data.get('seconds',{}).get(name):
            lines.append(f'{METRIC_NAMES.get(name,name)}：{count} 次')
    return '\n'.join(lines)


class RetryDialog(QDialog):
    def __init__(self,store,parent=None):
        super().__init__(parent)
        self.store=store
        self.setWindowTitle('按失败原因重试')
        layout=QVBoxLayout(self)
        layout.addWidget(QLabel('只筛选失败项，保留已成功来源及查询缓存；画面待人工项需人工复核。'))
        self.mode=QComboBox();self.mode.addItem('高清替换失败','image');self.mode.addItem('标签失败','tag')
        self.kind=QComboBox()
        for key,name in {'all':'全部失败原因',**KINDS}.items():self.kind.addItem(name,key)
        self.platform=QComboBox();self.platform.addItem('全部站点','')
        for site in ('SauceNAO','IQDB','Danbooru','Pixiv','Bilibili','X','Gelbooru','yande.re','Konachan'):
            self.platform.addItem(site,site)
        for box in (self.mode,self.kind,self.platform):
            layout.addWidget(box);box.currentIndexChanged.connect(self.refresh)
        self.preview=QTextEdit();self.preview.setReadOnly(True);layout.addWidget(self.preview)
        buttons=QHBoxLayout()
        run=QPushButton('重试所选原因');run.clicked.connect(self.accept);buttons.addWidget(run)
        cancel=QPushButton('取消');cancel.clicked.connect(self.reject);buttons.addWidget(cancel);layout.addLayout(buttons)
        self.resize(650,420);self.refresh()

    def spec(self):return RetrySpec(self.kind.currentData(),self.platform.currentData())

    def refresh(self):
        paths=self.store.retry_paths(self.spec(),self.mode.currentData())
        self.preview.setPlainText(f'符合条件 {len(paths)} 项\n'+'\n'.join(str(p) for p in paths))

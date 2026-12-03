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

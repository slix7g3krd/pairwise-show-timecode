# pairwise-show-timecode

## 领域

游戏、图形与多媒体

## 主题

演出时间码与灯光视频预卷

## 说明

时间码帧率识别、音频拉速补偿、cue按演出时钟。

初始状态下 `av/showcue.py` 中所有函数抛出 `NotImplementedError`，测试全部失败。
修复实现后运行：

```bash
python -m pytest -q
```

期望全部通过。

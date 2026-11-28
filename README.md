# 现场诊断摘要的限时取数与交接

时间为秒。代次由实装记录与探头报告给出。摘要样本的 device_ids 是本地证明，不是对外结果。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

`inputs/waveforms.json` 按记录号和设备保存实际合成波形。包内 values 是快速统计读数，逐秒采集值保存在波形资料中。转换版和各设备实际探头代次分别记录。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 -m unittest discover -s tests -v
```

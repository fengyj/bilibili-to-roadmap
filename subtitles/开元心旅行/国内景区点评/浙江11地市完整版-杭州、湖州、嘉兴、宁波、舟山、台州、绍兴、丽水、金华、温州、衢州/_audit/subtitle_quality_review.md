# 字幕质量审计报告

## 审查范围
- 目标文件：`浙江11地市完整版-杭州、湖州、嘉兴、宁波、舟山、台州、绍兴、丽水、金华、温州、衢州.srt`（视频目录根SRT，最终字幕）
- 目录：`subtitles/开元心旅行/国内景区点评/浙江11地市完整版-杭州、湖州、嘉兴、宁波、舟山、台州、绍兴、丽水、金华、温州、衢州`
- 审查方式：逐条核对时间轴与文本一致性，并交叉 `_audit` 与 `metadata.json` 可用证据

## 证据来源
- `metadata.json`
- `_audit/hardsub.srt`
- `_audit/evidence.md`

## 结果统计
- 字幕段数：198
- 较确定错误：0
- 疑点：0
- metadata.subtitle_source：`asr-paraformer`
- metadata.hardsub.verdict：`bad-ocr`

## 较确定错误清单
- 无

## 疑点清单
- 无

## 结论
- 未发现明显错误（未检出明显听错、术语错写、时间轴错位或显著分段标点异常）。

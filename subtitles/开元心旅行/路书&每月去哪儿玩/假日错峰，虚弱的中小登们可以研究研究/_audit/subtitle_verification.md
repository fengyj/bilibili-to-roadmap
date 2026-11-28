# 最终字幕静态证据核对（第一步）

- 视频：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/路书&每月去哪儿玩/假日错峰，虚弱的中小登们可以研究研究`
- 原报告：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/路书&每月去哪儿玩/假日错峰，虚弱的中小登们可以研究研究/_audit/subtitle_quality_review.md`
- 最终SRT：`假日错峰，虚弱的中小登们可以研究研究.srt`
- 核对方法：仅使用本地静态文件（最终SRT、metadata.hotwords、_audit/subtitle.ai-en.srt、_audit/hardsub.srt、_audit/llm/llm_corrections.json、路径标题上下文、同音规则），不访问网络、不做音视频回听。

## 结果统计
- 原报告“较确定错误”统计：1
- 实际可解析条目：1
- 确认错误：1
- 否决误报：0
- 证据不足：0

## 逐项核对
| 报告时间码 | old片段 | candidate | 静态证据 | 结论 | 建议 | 置信度 |
|---|---|---|---|---|---|---|
| 00:02:37,990 | 幺零零八六 | 10086 | 匹配SRT: 00:02:37,990 --> 00:02:54,310 (Δ0.00s)；old命中=是；原文片段命中=是；候选支持=hardsub.srt、llm_corrections | 确认错误 | 建议将“幺零零八六”更正为“10086”并复核前后句 | 高 |

## 下一步
- 是否需要媒体核对：可不需要
- 说明：仅“证据不足”条目建议进入回听/抓帧复核；其余可按静态结论处理。

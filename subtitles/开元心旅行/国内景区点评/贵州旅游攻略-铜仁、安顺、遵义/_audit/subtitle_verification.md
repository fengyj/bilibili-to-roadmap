# 最终字幕静态证据核对（第一步）

- 视频：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/国内景区点评/贵州旅游攻略-铜仁、安顺、遵义`
- 原报告：`/home/eric/code/bilibili-to-roadmap/subtitles/开元心旅行/国内景区点评/贵州旅游攻略-铜仁、安顺、遵义/_audit/subtitle_quality_review.md`
- 最终SRT：`贵州旅游攻略-铜仁、安顺、遵义.srt`
- 核对方法：仅使用本地静态文件（最终SRT、metadata.hotwords、_audit/subtitle.ai-en.srt、_audit/hardsub.srt、_audit/llm/llm_corrections.json、路径标题上下文、同音规则），不访问网络、不做音视频回听。

## 结果统计
- 原报告“较确定错误”统计：2
- 实际可解析条目：2
- 确认错误：1
- 否决误报：0
- 证据不足：1

## 逐项核对
| 报告时间码 | old片段 | candidate | 静态证据 | 结论 | 建议 | 置信度 |
|---|---|---|---|---|---|---|
| 00:05:55,010 | 没路可见 | 没路可走 | 匹配SRT: 00:05:55,010 --> 00:06:16,890 (Δ0.00s)；old命中=是；原文片段命中=是；候选支持=llm_corrections、同音规则 | 证据不足 | 仅LLM单证据，建议媒体回听/抓帧后再改 | 中 |
| 00:09:19,210 | 云峰八寨 | 云峰屯堡 | 匹配SRT: 00:09:19,210 --> 00:09:35,440 (Δ0.00s)；old命中=是；原文片段命中=是；候选支持=metadata.hotwords、llm_corrections | 确认错误 | 建议将“云峰八寨”更正为“云峰屯堡”并复核前后句 | 高 |

## 下一步
- 是否需要媒体核对：需要
- 说明：仅“证据不足”条目建议进入回听/抓帧复核；其余可按静态结论处理。

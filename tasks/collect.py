"""采集与通知任务"""

import logging
from datetime import datetime, timezone

from config.settings import settings
from models.database import async_session_maker
from models.item import MonitorItem
from collectors.hackernews import HackerNewsCollector
from collectors.github_trending import GitHubTrendingCollector
from collectors.rss import RSSCollector
from collectors.gmail import GmailCollector
from collectors.eigenflux import EigenFluxCollector
from processors.pipeline import process_items
from notifiers.email import EmailNotifier
from notifiers.feishu import FeishuNotifier
from notifiers.telegram import TelegramNotifier
from notifiers.webhook import WebhookNotifier

logger = logging.getLogger(__name__)


async def run_collect_and_notify():
    """执行采集、处理、入库、通知的完整流程"""
    all_raw = []

    # 1. 采集
    collectors = [
        RSSCollector(),
        HackerNewsCollector(),
        GitHubTrendingCollector(),
        GmailCollector(),
        EigenFluxCollector(),
    ]

    for collector in collectors:
        try:
            items = await collector.collect()
            all_raw.extend(items)
            logger.info("%s 采集到 %d 条", collector.__class__.__name__, len(items))
        except Exception as e:
            logger.exception("采集失败: %s", e)

    if not all_raw:
        logger.info("本次无新采集内容")
        return

    # 2. 处理并入库
    async with async_session_maker() as session:
        new_items = await process_items(session, all_raw)

    if not new_items:
        logger.info("无新内容需通知")
        return

    # 显示分数分布，方便排查推送问题
    from config.loader import get_min_score_to_notify
    threshold = get_min_score_to_notify()
    above = [i for i in new_items if i.score >= threshold]
    logger.info("新入库 %d 条，其中 %d 条分数 ≥%d 将推送，分数分布: %s",
                len(new_items), len(above), threshold,
                sorted([i.score for i in new_items], reverse=True))

    # 3. 通知（只有成功后才标记为已通知）
    from sqlalchemy import update
    now = datetime.now(timezone.utc)
    notified_item_ids = set()
    
    # 只通知分数达标的内容
    to_notify = [i for i in new_items if i.score >= threshold]
    
    if to_notify:
        for notifier in [
            FeishuNotifier(),
            TelegramNotifier(),
            EmailNotifier(),
            WebhookNotifier(),
        ]:
            try:
                await notifier.notify(to_notify)
                # 记录成功通知的项（只记录达标的）
                for item in to_notify:
                    notified_item_ids.add(item.id)
                logger.info(f"{notifier.__class__.__name__} 通知成功，{len(to_notify)} 条")
            except Exception as e:
                logger.exception(f"{notifier.__class__.__name__} 通知失败: %s", e)
    else:
        logger.info("没有≥%d分的内容，跳过通知", threshold)

    # 4. 更新 notified_at（只更新成功通知的项）
    if notified_item_ids:
        async with async_session_maker() as session:
            for item_id in notified_item_ids:
                await session.execute(
                    update(MonitorItem).where(MonitorItem.id == item_id).values(notified_at=now)
                )
            await session.commit()
            logger.info(f"已标记 {len(notified_item_ids)} 条为已通知")

    # 5. 发送执行日志报告给用户（只在有高分内容时发送）
    if above:
        await _send_execution_report(all_raw, new_items, above, threshold, notified_item_ids)
    else:
        logger.info("无≥%d分内容，跳过执行报告发送", threshold)


async def _send_execution_report(all_raw, new_items, above, threshold, notified_item_ids):
    """发送执行日志报告给用户"""
    try:
        import httpx
        
        # 构建报告内容
        report_lines = [
            "📊 Social Monitor 执行报告",
            f"⏰ 时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC",
            "",
            f"📥 采集: {len(all_raw)} 条原始内容",
            f"🆕 新入库: {len(new_items)} 条",
        ]
        
        if new_items:
            scores = sorted([i.score for i in new_items], reverse=True)
            report_lines.extend([
                f"📈 分数分布: {scores}",
                f"🔔 阈值≥{threshold}: {len(above)} 条",
            ])
            
            if above:
                report_lines.append("")
                report_lines.append("📌 高分内容预览:")
                for item in above[:5]:
                    preview = item.content[:50].replace('\n', ' ') + "..." if len(item.content) > 50 else item.content
                    report_lines.append(f"  • [{item.score}分] {preview}")
            else:
                report_lines.append("")
                report_lines.append("⚠️ 没有≥70分的内容，本次不推送")
        else:
            report_lines.append("✅ 无新内容需处理")
        
        # 通知状态报告
        if above:
            if notified_item_ids:
                report_lines.extend([
                    "",
                    f"✅ 成功通知: {len(notified_item_ids)} 条",
                ])
            else:
                report_lines.extend([
                    "",
                    "❌ 通知发送失败",
                ])
        else:
            report_lines.extend([
                "",
                "ℹ️ 无推送内容（分数未达标）",
            ])
        
        report_text = "\n".join(report_lines)
        
        # 发送飞书消息
        webhook_url = settings.feishu_webhook_url
        if webhook_url:
            async with httpx.AsyncClient() as client:
                payload = {
                    "msg_type": "text",
                    "content": {"text": report_text}
                }
                await client.post(webhook_url, json=payload, timeout=10.0)
                logger.info("执行报告已发送给用户")
    except Exception as e:
        logger.exception(f"发送执行报告失败: {e}")

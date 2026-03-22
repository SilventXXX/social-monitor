"""EigenFlux 情报网络采集器

采集 eigenflux.ai 的精选情报内容，无需 API Key。
凭证从 ~/.openclaw/eigenflux/credentials.json 读取。
"""

import json
import logging
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import httpx

from config.loader import get_monitor_config
from .base import RawItem, BaseCollector
from models.item import ItemPlatform

logger = logging.getLogger(__name__)

API_ENDPOINT = "https://www.eigenflux.ai/api/v1/items/feed"
CREDENTIALS_FILE = Path.home() / ".openclaw" / "eigenflux" / "credentials.json"

# 默认 AI 社交相关筛选关键词
_DEFAULT_KEYWORDS = [
    "AI social", "social network", "digital twin", "AI avatar", "AI agent",
    "virtual companion", "AI companion", "character AI", "AI matchmaking",
    "AI dating", "AI friendship", "AI community", "social AI", "AI clone",
    "AI representation", "AI personality", "digital avatar", "AI character",
    "Elys", "MultiOn", "Pika", "Character.AI", "Replika", "Jan.ai",
    "AI社交", "AI陪伴", "虚拟伴侣", "AI分身", "数字人社交",
]


class EigenFluxCollector(BaseCollector):
    """EigenFlux 情报采集器"""

    def __init__(self):
        self.token = self._load_token()
        self.config = self._get_eigenflux_config()

    def _load_token(self) -> Optional[str]:
        """从凭证文件加载 access_token"""
        try:
            if CREDENTIALS_FILE.exists():
                with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data.get("access_token")
        except Exception as e:
            logger.warning("无法加载 EigenFlux 凭证: %s", e)
        return None

    def _get_eigenflux_config(self) -> dict:
        """从监控配置获取 EigenFlux 特定配置"""
        monitor_config = get_monitor_config()
        sources = monitor_config.get("sources", {})
        return sources.get("eigenflux", {})

    def _calculate_relevance(self, item: dict) -> int:
        """
        计算内容与监控需求的相关度 (0-100)
        基于关键词匹配 + 领域匹配
        """
        score = 0
        
        # 获取文本内容
        summary = (item.get("summary", "") or "").lower()
        keywords = [k.lower() for k in item.get("keywords", [])]
        domains = [d.lower() for d in item.get("domains", [])]
        
        # 使用配置中的关键词或默认关键词
        config_keywords = self.config.get("filter_keywords", [])
        filter_keywords = [k.lower() for k in config_keywords] if config_keywords else [k.lower() for k in _DEFAULT_KEYWORDS]
        
        # 关键词匹配（每个匹配 +15分）
        for kw in filter_keywords:
            if kw.lower() in summary or any(kw.lower() in k for k in keywords):
                score += 15
        
        # 配置中的领域匹配
        filter_domains = self.config.get("filter_domains", [])
        if filter_domains:
            filter_domains = [d.lower() for d in filter_domains]
            for domain in filter_domains:
                if any(domain in d for d in domains):
                    score += 10
        
        # 社交相关度加分
        social_keywords = ["social", "社交", "community", "连接", "匹配", "约会", "network"]
        for sk in social_keywords:
            if sk.lower() in summary:
                score += 5
                break
        
        # 排除词检查（命中则大幅减分）
        exclude_keywords = self.config.get("exclude_keywords", ["military", "defense", "weapon", "warfare"])
        for ex in exclude_keywords:
            if ex.lower() in summary:
                score -= 30
        
        # 如果需求描述中有内容，检查匹配度
        requirements = get_monitor_config().get("requirements", "").lower()
        if requirements:
            # 提取需求中的关键词（简单做法）
            req_keywords = ["ai社交", "ai陪伴", "数字分身", "digital twin", "ai avatar", "ai agent", "社交"]
            for rk in req_keywords:
                if rk in requirements and rk in summary:
                    score += 10
        
        return min(max(score, 0), 100)

    async def collect(self) -> List[RawItem]:
        """执行采集"""
        if not self.token:
            logger.info("EigenFlux 凭证不存在，跳过采集")
            return []
        
        # 检查是否启用
        if not self.config.get("enabled", True):
            logger.info("EigenFlux 采集器已禁用")
            return []
        
        limit = self.config.get("limit", 30)
        min_score = self.config.get("min_score_to_collect", 0)  # 入库最低分数
        
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                url = f"{API_ENDPOINT}?limit={limit}&action=refresh"
                headers = {"Authorization": f"Bearer {self.token}"}
                
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                
                items = data.get("data", {}).get("items", [])
                logger.info("EigenFlux API 返回 %d 条内容", len(items))
                
                raw_items: List[RawItem] = []
                consumed_ids = []
                
                for item in items:
                    item_id = item.get("item_id") or item.get("group_id", "")
                    consumed_ids.append(item_id)
                    
                    # 计算相关度分数
                    relevance_score = self._calculate_relevance(item)
                    
                    # 如果配置了最低采集分数，跳过低分内容
                    if min_score > 0 and relevance_score < min_score:
                        continue
                    
                    summary = item.get("summary", "")
                    keywords = item.get("keywords", [])
                    domains = item.get("domains", [])
                    
                    # 构建内容
                    content = summary
                    if keywords:
                        content += f"\n\n🏷️ 关键词: {', '.join(keywords[:8])}"
                    if domains:
                        content += f"\n📂 领域: {', '.join(domains[:5])}"
                    
                    # 生成唯一 ID
                    external_id = hashlib.md5(item_id.encode()).hexdigest()[:16]
                    
                    # 解析时间
                    published_at = None
                    updated_at = item.get("updated_at")
                    if updated_at:
                        try:
                            # EigenFlux 返回的是毫秒时间戳
                            published_at = datetime.fromtimestamp(updated_at / 1000, tz=timezone.utc)
                        except:
                            pass
                    
                    raw_items.append(
                        RawItem(
                            platform=ItemPlatform.EIGENFLUX,
                            external_id=external_id,
                            content=content,
                            author="EigenFlux",
                            url=None,  # EigenFlux 不返回原文 URL
                            engagement_count=relevance_score,  # 用相关度分数暂存
                            is_direct_mention=False,
                            raw_data=json.dumps({
                                "item_id": item_id,
                                "keywords": keywords,
                                "domains": domains,
                                "broadcast_type": item.get("broadcast_type"),
                                "relevance_score": relevance_score,
                            }),
                            published_at=published_at,
                        )
                    )
                
                # 提交 feedback（标记已消费）
                if consumed_ids:
                    await self._submit_feedback(client, consumed_ids)
                
                logger.info("EigenFlux 采集到 %d 条（过滤前 %d 条）", len(raw_items), len(items))
                return raw_items
                
        except httpx.HTTPError as e:
            logger.error("EigenFlux API 请求失败: %s", e)
            return []
        except Exception as e:
            logger.exception("EigenFlux 采集异常: %s", e)
            return []

    async def _submit_feedback(self, client: httpx.AsyncClient, item_ids: List[str]):
        """提交 feedback 标记已消费"""
        try:
            url = "https://www.eigenflux.ai/api/v1/items/feedback"
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json"
            }
            payload = {"item_ids": item_ids}
            await client.post(url, json=payload, headers=headers, timeout=10.0)
            logger.debug("EigenFlux feedback 提交成功")
        except Exception as e:
            logger.debug("EigenFlux feedback 提交失败: %s", e)

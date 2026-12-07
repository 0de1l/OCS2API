# -*- coding: utf-8 -*-
"""
工具函数模块
包含缓存管理、多模态图片校验、答案处理和提示词构造等辅助功能
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Union

MAX_IMAGES_PER_REQUEST = 8
MAX_IMAGE_ITEM_BYTES = 4 * 1024 * 1024
MAX_TOTAL_IMAGES_BYTES = 12 * 1024 * 1024

_DATA_IMAGE_PATTERN = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+",
    re.IGNORECASE,
)
_HTTP_URL_PATTERN = re.compile(r"^https?://\S+$", re.IGNORECASE)


def normalize_images(raw_images: Any) -> List[str]:
    """Validate and normalize image inputs from OCS or Web test requests."""
    if raw_images is None or raw_images == "":
        return []

    candidates: List[str] = []
    if isinstance(raw_images, list):
        for item in raw_images:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    elif isinstance(raw_images, str):
        text = raw_images.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return normalize_images(parsed)
        data_matches = _DATA_IMAGE_PATTERN.findall(text)
        if data_matches:
            candidates.extend(m.strip() for m in data_matches)
        elif _HTTP_URL_PATTERN.match(text):
            candidates.append(text)
        else:
            raise ValueError("images 字段格式无效，仅支持图片 Base64 Data URL 或 HTTP(S) 链接")
    else:
        raise ValueError("images 字段必须是字符串数组")

    if len(candidates) > MAX_IMAGES_PER_REQUEST:
        raise ValueError(f"单题图片数量超过上限（最多 {MAX_IMAGES_PER_REQUEST} 张）")

    normalized: List[str] = []
    total_bytes = 0
    for item in candidates:
        cleaned = re.sub(r"\s+", "", item) if item.lower().startswith("data:image/") else item.strip()
        is_data_url = bool(_DATA_IMAGE_PATTERN.fullmatch(cleaned))
        is_http_url = bool(_HTTP_URL_PATTERN.fullmatch(cleaned))
        if not (is_data_url or is_http_url):
            raise ValueError("包含无效的图片地址，仅支持 data:image/...;base64,... 或 HTTP(S) 图片链接")

        size = len(cleaned.encode("utf-8"))
        if size > MAX_IMAGE_ITEM_BYTES:
            raise ValueError("单张图片大小超过 4MB 上限")
        total_bytes += size
        if total_bytes > MAX_TOTAL_IMAGES_BYTES:
            raise ValueError("单次请求图片总大小超过 12MB 上限")
        normalized.append(cleaned)

    return normalized


def compute_images_hash(images: List[str]) -> str:
    """Compute a stable short hash for a sequence of images."""
    if not images:
        return ""
    payload = json.dumps(images, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


class SimpleCache:
    """简单的内存缓存实现"""

    def __init__(self, expiration_seconds: int = 86400):
        self.cache: Dict[str, tuple[float, str]] = {}
        self.expiration = expiration_seconds

    def _generate_key(
        self,
        question: str,
        question_type: str,
        options: str,
        images_hash: str = "",
    ) -> str:
        content = f"{question}|{question_type}|{options}"
        if images_hash:
            content += f"|img:{images_hash}"
        return hashlib.md5(content.encode("utf-8")).hexdigest()

    def get(
        self,
        question: str,
        question_type: str = "",
        options: str = "",
        images_hash: str = "",
    ) -> Optional[str]:
        key = self._generate_key(question, question_type, options, images_hash)
        if key in self.cache:
            timestamp, value = self.cache[key]
            if time.time() - timestamp < self.expiration:
                return value
            del self.cache[key]
        return None

    def set(
        self,
        question: str,
        answer: str,
        question_type: str = "",
        options: str = "",
        images_hash: str = "",
    ) -> None:
        key = self._generate_key(question, question_type, options, images_hash)
        self.cache[key] = (time.time(), answer)

    def clear(self) -> None:
        self.cache.clear()

    def remove_expired(self) -> int:
        now = time.time()
        expired_keys = [
            key for key, (timestamp, _) in self.cache.items()
            if now - timestamp >= self.expiration
        ]
        for key in expired_keys:
            del self.cache[key]
        return len(expired_keys)


def format_answer_for_ocs(question: str, answer: str) -> Dict[str, Any]:
    """格式化答案为 OCS 期望的格式"""
    return {
        "code": 1,
        "question": question,
        "answer": answer,
    }


def parse_question_and_options(
    question: str,
    options: str,
    question_type: str,
    has_images: bool = False,
) -> str:
    """解析问题和选项，为 OpenAI API 构建提示文本"""
    prompt = f"问题: {question}\n"

    type_prompts = {
        "single": "这是一道单选题。",
        "multiple": "这是一道多选题，答案请用#符号分隔。",
        "judgement": "这是一道判断题，需要回答：正确/对/true/√ 或者 错误/错/false/×。",
        "completion": "这是一道填空题。",
    }

    if question_type in type_prompts:
        prompt += f"{type_prompts[question_type]}\n"

    if options:
        prompt += f"选项:\n{options}\n"

    if has_images:
        prompt += "题目或选项中包含图片或数学公式，请结合下方按顺序编号的 [图片1]、[图片2] 等图像内容准确识别并作答。"
    prompt += "请直接给出答案，不要解释。"
    return prompt


def build_user_message_content(
    question: str,
    options: str,
    question_type: str,
    images: Optional[List[str]] = None,
    suggestion_title: str = "",
    suggestion_options: str = "",
) -> Union[str, List[Dict[str, Any]]]:
    """构建发给 Chat Completions 的 user message content（纯文本或多模态数组）"""
    image_list = images or []
    if not image_list:
        return parse_question_and_options(question, options, question_type, has_images=False)

    effective_question = suggestion_title.strip() if suggestion_title and suggestion_title.strip() else question
    effective_options = suggestion_options.strip() if suggestion_options and suggestion_options.strip() else options
    prompt = parse_question_and_options(
        effective_question,
        effective_options,
        question_type,
        has_images=True,
    )
    parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for index, img_url in enumerate(image_list, start=1):
        parts.append({"type": "text", "text": f"[图片{index}]"})
        parts.append({"type": "image_url", "image_url": {"url": img_url}})
    return parts


def extract_answer(ai_response: str, question_type: str) -> str:
    """从 AI 响应中提取答案"""
    if question_type == "multiple":
        lines = ai_response.split("\n")
        for line in lines:
            if any(opt in line.upper() for opt in ["A", "B", "C", "D"]) and "#" not in line:
                options = [opt for opt in ["A", "B", "C", "D", "E", "F"] if opt in line.upper()]
                return "#".join(options)
    return ai_response

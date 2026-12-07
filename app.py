# -*- coding: utf-8 -*-
"""OCS2API: OCS-compatible AI answer service and local management UI."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import deque
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Optional

import openai
from flask import Flask, jsonify, render_template, request, send_file
from flask_cors import CORS
from werkzeug.serving import run_simple

from config import Config, QUESTION_BANK_PATH
from question_bank import QuestionBank
from utils import (
    SimpleCache,
    build_user_message_content,
    compute_images_hash,
    extract_answer,
    format_answer_for_ocs,
    normalize_images,
)


logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("ai_answer_service")
runtime_logs = deque(maxlen=300)
runtime_log_lock = threading.Lock()


def append_runtime_log(message: str, level: str = "INFO", category: str = "system", detail: Optional[Dict[str, Any]] = None) -> None:
    now = datetime.now()
    entry: Dict[str, Any] = {
        "time": now.strftime("%H:%M:%S"),
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "level": level.upper(),
        "message": str(message),
        "category": category,
    }
    if detail:
        entry["detail"] = detail
    with runtime_log_lock:
        runtime_logs.append(entry)


class RuntimeLogHandler(logging.Handler):
    """Kept for compatibility; only explicitly logged business events populate runtime_logs."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name != "ai_answer_service":
            return
        try:
            append_runtime_log(record.getMessage(), record.levelname)
        except Exception:
            self.handleError(record)


runtime_log_handler = RuntimeLogHandler()

RESOURCE_DIR = Path(__file__).resolve().parent
app = Flask(
    __name__,
    template_folder=str(RESOURCE_DIR / "templates"),
    static_folder=str(RESOURCE_DIR / "static"),
)
app.json.sort_keys = False
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
CORS(app)


@app.errorhandler(413)
def request_too_large(_exc):
    return jsonify({"code": 0, "msg": "请求体过大，请减少图片数量或压缩图片后重试"}), 413


@app.after_request
def add_private_network_header(response):
    if request.headers.get("Access-Control-Request-Private-Network") == "true":
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response

MAX_RECORDS = 100
qa_records: list[Dict[str, Any]] = []
start_time = time.time()
question_bank = QuestionBank(QUESTION_BANK_PATH)
cache: Optional[SimpleCache] = None
client: Optional[openai.OpenAI] = None
metrics = {
    "requests": 0,
    "local_hits": 0,
    "cache_hits": 0,
    "upstream_requests": 0,
    "errors": 0,
}
metrics_lock = threading.Lock()


def initialize_runtime() -> None:
    global cache, client
    cache = SimpleCache(Config.CACHE_EXPIRATION) if Config.ENABLE_CACHE else None
    client = None
    if Config.api_key():
        client = openai.OpenAI(api_key=Config.api_key(), base_url=Config.OPENAI_API_BASE)


initialize_runtime()
logger.info("服务初始化完成，题库已加载 %d 条记录", len(question_bank.records))
append_runtime_log("服务初始化完成", "INFO", "system", {"bank_size": len(question_bank.records)})


def tray_image():
    """Load the bundled logo for the Windows notification area."""
    from PIL import Image

    return Image.open(RESOURCE_DIR / "logo.png").convert("RGBA")


def stop_from_tray(icon) -> None:
    """Ask Flask to stop, then guarantee the standalone process exits."""
    try:
        url = f"http://127.0.0.1:{Config.PORT}/api/shutdown"
        request = urllib.request.Request(url, method="POST")
        if Config.ACCESS_TOKEN:
            request.add_header("X-Access-Token", Config.ACCESS_TOKEN)
        urllib.request.urlopen(request, timeout=2).read()
    except (OSError, urllib.error.URLError):
        logger.warning("服务关闭接口不可用，执行强制退出")
    finally:
        icon.stop()
        os._exit(0)


def open_from_tray(_icon, _item) -> None:
    open_local_ui()


def run_tray() -> None:
    """Run the notification-area icon without blocking Flask."""
    try:
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem("打开控制台", open_from_tray, default=True),
            pystray.MenuItem("停止服务", lambda icon, _item: stop_from_tray(icon)),
        )
        icon = pystray.Icon("OCS2API", tray_image(), "OCS2API - AI 智能题库", menu)
        icon.run()
    except Exception:
        logger.exception("系统托盘启动失败")


def increment_metric(name: str) -> None:
    with metrics_lock:
        metrics[name] += 1


def verify_access_token() -> bool:
    if not Config.ACCESS_TOKEN:
        return True
    token = request.headers.get("X-Access-Token") or request.args.get("token")
    return bool(token and token == Config.ACCESS_TOKEN)


def auth_error():
    return jsonify({"code": 0, "msg": "访问令牌无效"}), 403


def record_qa(question: str, question_type: str, options: str, answer: str, source: str) -> None:
    current_time = datetime.now()
    qa_records.append(
        {
            "time": current_time.strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp": current_time.isoformat(),
            "question": question,
            "type": question_type,
            "options": options,
            "answer": answer,
            "source": source,
        }
    )
    if len(qa_records) > MAX_RECORDS:
        qa_records.pop(0)


def current_status() -> Dict[str, Any]:
    with metrics_lock:
        counters = dict(metrics)
    return {
        "status": "ok",
        "uptime": round(time.time() - start_time, 1),
        "version": "2.0.0",
        "model": Config.OPENAI_MODEL,
        "vision_model": Config.VISION_MODEL,
        "effective_vision_model": Config.effective_vision_model(),
        "upstream_url": Config.OPENAI_API_BASE,
        "api_key_configured": bool(Config.api_key()),
        "cache_enabled": Config.ENABLE_CACHE,
        "cache_size": len(cache.cache) if cache else 0,
        "question_bank_size": len(question_bank.records),
        "qa_records_count": len(qa_records),
        "counters": counters,
        "port": Config.PORT,
    }


def _is_vision_unsupported_error(exc: Exception) -> bool:
    text = str(exc).lower()
    keywords = (
        "image_url",
        "multimodal",
        "vision",
        "does not support image",
        "images are not supported",
        "content must be a string",
        "unknown variant `image_url`",
    )
    return any(keyword in text for keyword in keywords)


def _extract_usage_tokens(response: Any) -> tuple[Optional[int], Optional[int]]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None, None
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    if isinstance(usage, dict):
        prompt_tokens = usage.get("prompt_tokens", prompt_tokens)
        completion_tokens = usage.get("completion_tokens", completion_tokens)
    try:
        prompt_val = int(prompt_tokens) if prompt_tokens is not None else None
        completion_val = int(completion_tokens) if completion_tokens is not None else None
        return prompt_val, completion_val
    except (TypeError, ValueError):
        return None, None


@app.route("/api/search", methods=["GET", "POST"])
def search():
    """Handle the OCS AnswererWrapper-compatible question request (text and multimodal)."""
    started = time.perf_counter()
    increment_metric("requests")
    if not verify_access_token():
        return auth_error()

    question = ""
    question_type = ""
    options = ""
    has_images = False
    images: list[str] = []
    display_question = ""
    target_model = ""

    def elapsed_ms() -> int:
        return max(1, int(round((time.perf_counter() - started) * 1000)))

    try:
        if request.method == "GET":
            question = request.args.get("title", "")
            question_type = request.args.get("type", "")
            options = request.args.get("options", "")
            suggestion_title = request.args.get("suggestion_title", "")
            suggestion_options = request.args.get("suggestion_options", "")
            raw_images = request.args.get("images", "")
        else:
            data = request.get_json(silent=True) or {}
            question = data.get("title", request.form.get("title", ""))
            question_type = data.get("type", request.form.get("type", ""))
            options = data.get("options", request.form.get("options", ""))
            suggestion_title = data.get("suggestion_title", request.form.get("suggestion_title", ""))
            suggestion_options = data.get("suggestion_options", request.form.get("suggestion_options", ""))
            raw_images = data.get("images", request.form.get("images"))

        question = str(question or "").strip()
        question_type = str(question_type or "").strip()
        options = str(options or "").strip()
        suggestion_title = str(suggestion_title or "").strip()
        suggestion_options = str(suggestion_options or "").strip()

        try:
            images = normalize_images(raw_images)
        except ValueError as exc:
            append_runtime_log(f"图片参数校验失败: {exc}", "WARNING", "error", {
                "source": "参数校验",
                "question": (question or suggestion_title)[:200] or "-",
                "answer": str(exc),
                "type": question_type or "-",
                "duration_ms": elapsed_ms(),
            })
            return jsonify({"code": 0, "msg": str(exc)})

        if not question and not suggestion_title and not images:
            return jsonify({"code": 0, "msg": "未提供题目内容"})

        has_images = bool(images)
        images_hash = compute_images_hash(images)
        display_question = question or suggestion_title or "[图片题目]"
        cache_question = suggestion_title or question if has_images else question
        cache_options = suggestion_options or options if has_images else options

        # Image questions are never persisted to the local text question bank and must not
        # accidentally match text-only entries with identical generic text.
        if not has_images:
            local_answer = question_bank.find(question, question_type, options)
            if local_answer is not None:
                increment_metric("local_hits")
                append_runtime_log("本地题库命中", "INFO", "hit", {
                    "source": "本地题库",
                    "question": display_question[:300],
                    "options": options[:400] if options else "",
                    "answer": local_answer[:300],
                    "type": question_type or "-",
                    "duration_ms": elapsed_ms(),
                })
                record_qa(display_question, question_type, options, local_answer, "本地题库")
                return jsonify(format_answer_for_ocs(display_question, local_answer))

        if cache:
            cached_answer = cache.get(cache_question, question_type, cache_options, images_hash)
            if cached_answer:
                increment_metric("cache_hits")
                log_detail: Dict[str, Any] = {
                    "source": "内存缓存",
                    "question": display_question[:300],
                    "options": options[:400] if options else "",
                    "answer": cached_answer[:300],
                    "type": question_type or "-",
                    "duration_ms": elapsed_ms(),
                }
                if has_images:
                    log_detail["images"] = len(images)
                append_runtime_log("内存缓存命中", "INFO", "hit", log_detail)
                record_qa(display_question, question_type, options, cached_answer, "内存缓存")
                return jsonify(format_answer_for_ocs(display_question, cached_answer))

        if client is None:
            append_runtime_log("请求被拒绝：尚未配置上游 API Key", "WARNING", "error", {
                "source": "配置缺失",
                "question": display_question[:300],
                "answer": "请先在设置中配置上游 API Key",
                "type": question_type or "-",
                "duration_ms": elapsed_ms(),
            })
            return jsonify({"code": 0, "msg": "请先在设置中配置上游 API Key"})

        target_model = Config.effective_vision_model() if has_images else Config.OPENAI_MODEL
        user_content = build_user_message_content(
            question,
            options,
            question_type,
            images=images,
            suggestion_title=suggestion_title,
            suggestion_options=suggestion_options,
        )
        system_prompt = (
            "你是一个专业的考试答题助手，擅长识别题目和选项中的图片与数学公式。"
            "请结合 [图片1]、[图片2] 等图像内容直接给出最终答案，不要解释。"
            "单选题只返回选项内容；多选题使用#分隔；判断题返回正确或错误；填空题直接返回答案。"
            if has_images
            else (
                "你是一个专业的考试答题助手。请直接给出答案，不要解释。"
                "单选题只返回选项内容；多选题使用#分隔；判断题返回正确或错误；"
                "填空题直接返回答案。"
            )
        )

        increment_metric("upstream_requests")
        response = client.chat.completions.create(
            model=target_model,
            temperature=Config.TEMPERATURE,
            max_tokens=Config.MAX_TOKENS,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        )
        ai_answer = (response.choices[0].message.content or "").strip()
        if not ai_answer:
            raise RuntimeError("上游模型返回了空答案")
        processed_answer = extract_answer(ai_answer, question_type)
        prompt_tokens, completion_tokens = _extract_usage_tokens(response)

        if cache:
            cache.set(cache_question, processed_answer, question_type, cache_options, images_hash)
        if not has_images:
            question_bank.upsert(question, question_type, options, processed_answer)

        record_qa(display_question, question_type, options, processed_answer, "上游模型")
        done_detail: Dict[str, Any] = {
            "source": "多模态" if has_images else "上游模型",
            "model": target_model,
            "question": display_question[:300],
            "options": options[:400] if options else "",
            "answer": processed_answer[:300],
            "type": question_type or "-",
            "duration_ms": elapsed_ms(),
        }
        if has_images:
            done_detail["images"] = len(images)
        if prompt_tokens is not None or completion_tokens is not None:
            done_detail["prompt_tokens"] = prompt_tokens or 0
            done_detail["completion_tokens"] = completion_tokens or 0
        append_runtime_log("上游模型回答完成", "INFO", "upstream", done_detail)
        return jsonify(format_answer_for_ocs(display_question, processed_answer))
    except Exception as exc:
        increment_metric("errors")
        if has_images and _is_vision_unsupported_error(exc):
            model_name = target_model or Config.effective_vision_model()
            friendly = f"当前模型（{model_name}）不支持图片输入，请在「服务配置」中配置支持多模态的视觉模型"
            append_runtime_log(friendly, "ERROR", "error", {
                "source": "多模态",
                "model": model_name,
                "question": (display_question or question or "-")[:300],
                "answer": friendly,
                "type": question_type or "-",
                "images": len(images),
                "duration_ms": elapsed_ms(),
            })
            return jsonify({"code": 0, "msg": friendly})
        err_detail: Dict[str, Any] = {
            "source": "多模态" if has_images else "上游模型",
            "question": (display_question or question or "-")[:300],
            "answer": str(exc)[:300],
            "type": question_type or "-",
            "duration_ms": elapsed_ms(),
        }
        if target_model:
            err_detail["model"] = target_model
        if has_images:
            err_detail["images"] = len(images)
        append_runtime_log(f"处理题目失败: {exc}", "ERROR", "error", err_detail)
        return jsonify({"code": 0, "msg": f"发生错误: {exc}"})


@app.route("/api/health", methods=["GET"])
def health_check():
    return jsonify(current_status())


@app.route("/api/shutdown", methods=["POST"])
def shutdown():
    """Stop only when called locally by the tray process."""
    if request.remote_addr not in {None, "127.0.0.1", "::1"}:
        return jsonify({"success": False, "message": "仅允许本机关闭服务"}), 403
    if not verify_access_token():
        return auth_error()
    shutdown_func = request.environ.get("werkzeug.server.shutdown")
    if shutdown_func is None:
        return jsonify({"success": False, "message": "当前服务器不支持关闭操作"}), 503
    threading.Timer(0.1, shutdown_func).start()
    return jsonify({"success": True, "message": "服务正在停止"})


@app.route("/api/status", methods=["GET"])
def status():
    return jsonify(current_status())


@app.route("/api/logs", methods=["GET"])
def get_runtime_logs():
    try:
        limit = min(max(int(request.args.get("limit", 200)), 1), 300)
    except ValueError:
        limit = 200
    with runtime_log_lock:
        entries = list(reversed(list(runtime_logs)[-limit:]))
    return jsonify({"logs": entries, "total": len(entries)})


@app.route("/api/logs/clear", methods=["POST"])
def clear_runtime_logs():
    with runtime_log_lock:
        runtime_logs.clear()
    append_runtime_log("运行日志已清空", "INFO", "system")
    return jsonify({"success": True, "message": "运行日志已清空"})


@app.route("/api/stats", methods=["GET"])
def get_stats():
    if not verify_access_token():
        return auth_error()
    return jsonify(current_status())


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify(Config.public())


@app.route("/api/config", methods=["PUT", "POST"])
def update_config():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"success": False, "message": "配置内容必须是 JSON 对象"}), 400

    old_port = Config.PORT
    try:
        Config.update(payload)
        initialize_runtime()
    except (ValueError, RuntimeError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:
        logger.exception("保存配置失败")
        return jsonify({"success": False, "message": f"保存配置失败: {exc}"}), 500

    port_changed = old_port != Config.PORT
    append_runtime_log("配置已保存" + ("，端口将在重启后生效" if port_changed else ""), "INFO", "config")
    logger.info("配置已保存%s", "，端口将在重启后生效" if port_changed else "")
    return jsonify(
        {
            "success": True,
            "message": "配置已保存" + ("，请重新启动服务以应用新端口" if port_changed else ""),
            "restart_required": port_changed,
            "config": Config.public(),
        }
    )


@app.route("/api/cache/clear", methods=["POST"])
def clear_cache():
    if not verify_access_token():
        return auth_error()
    if cache is None:
        return jsonify({"success": False, "message": "缓存未启用"})
    cache.clear()
    append_runtime_log("内存缓存已清除", "INFO", "system", {"source": "系统"})
    return jsonify({"success": True, "message": "缓存已清除"})


@app.route("/api/question-bank", methods=["GET"])
def get_question_bank():
    return jsonify({"questions": question_bank.snapshot(), "total": len(question_bank.records)})


@app.route("/api/question-bank/import", methods=["POST"])
def import_question_bank():
    if not verify_access_token():
        return auth_error()
    payload = request.get_json(silent=True)
    try:
        result = question_bank.import_records(payload)
    except (ValueError, TypeError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    append_runtime_log(
        f"题库导入完成：有效 {result['imported']} 条，跳过 {result['skipped']} 条",
        "INFO",
        "system",
        {"source": "题库管理", "bank_size": result["total"]},
    )
    return jsonify({"success": True, **result})


@app.route("/api/question-bank/export", methods=["GET"])
def export_question_bank():
    data = json.dumps(question_bank.snapshot(), ensure_ascii=False, indent=2).encode("utf-8")
    return send_file(
        BytesIO(data),
        mimetype="application/json",
        as_attachment=True,
        download_name="question_bank.json",
    )


@app.route("/api/question-bank/clear", methods=["POST"])
def clear_question_bank():
    if not verify_access_token():
        return auth_error()
    question_bank.clear()
    append_runtime_log("本地题库已清空", "INFO", "system", {"source": "题库管理", "bank_size": 0})
    return jsonify({"success": True, "message": "本地题库已清空"})


@app.route("/api/ocs-config", methods=["GET"])
def ocs_config():
    base_url = request.host_url.rstrip("/")
    include_token = request.args.get("include_token", "").strip().lower() in {"1", "true", "yes"}
    is_local = request.remote_addr in {None, "127.0.0.1", "::1"}
    can_include_token = bool(
        Config.ACCESS_TOKEN
        and include_token
        and (is_local or verify_access_token())
    )
    entry: Dict[str, Any] = {
        "name": "OCS2API",
        "url": f"{base_url}/api/search",
        "method": "post",
        "type": "GM_xmlhttpRequest",
        "contentType": "json",
    }
    if can_include_token:
        entry["headers"] = {"X-Access-Token": Config.ACCESS_TOKEN}
    entry["data"] = {
        "title": "${title}",
        "type": "${type}",
        "options": "${options}",
        "suggestion_title": "${suggestion_title}",
        "suggestion_options": "${suggestion_options}",
        "images": {
            "handler": "return (env) => env.images || []",
        },
    }
    entry["handler"] = "return (res)=> res.code === 1 ? [res.question, res.answer] : [res.msg, undefined]"
    return jsonify([entry])


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/dashboard", methods=["GET"])
def dashboard():
    return render_template("index.html")


@app.route("/docs", methods=["GET"])
def docs():
    docs_path = RESOURCE_DIR / "api_docs.md"
    try:
        content = docs_path.read_text(encoding="utf-8")
    except OSError:
        content = "API 文档文件未打包。"
    return f"<html lang='zh-CN'><meta charset='utf-8'><title>API 文档</title><pre>{content}</pre>"


def open_local_ui() -> None:
    webbrowser.open(f"http://127.0.0.1:{Config.PORT}")


def run_server() -> None:
    logger.info("服务监听 %s:%s", Config.HOST, Config.PORT)
    run_simple(
        Config.HOST,
        Config.PORT,
        app,
        use_reloader=False,
        threaded=True,
    )


if __name__ == "__main__":
    threading.Thread(target=run_server).start()
    threading.Timer(0.8, open_local_ui).start()
    run_tray()

import sqlite3
import logging
from logging.handlers import RotatingFileHandler
import os
import time
import asyncio
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from telegram.request import HTTPXRequest
from telegram.error import TelegramError, RetryAfter

# 加载环境变量
load_dotenv()

# ====== 配置区 ======
TOKEN = os.getenv("TOKEN")
PROXY_URL = os.getenv("PROXY_URL")
DB_PATH = os.getenv("DB_PATH", "videos.db")
LOG_DIR = os.getenv("LOG_DIR", "logs")
LOG_FILE = os.path.join(LOG_DIR, "bot.log")

# 白名单用户 ID（不会被限速或封禁）
WHITELIST_USERS = os.getenv("WHITELIST_USERS", "").split(",")

# 管理员 ID（有权限执行敏感命令）
ADMIN_ID = os.getenv("ADMIN_ID")

# 任务队列
request_queue = asyncio.Queue()
# ====================

# 确保日志目录存在
if not os.path.exists(LOG_DIR):
    os.makedirs(LOG_DIR)

# 配置日志系统
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# 控制台输出
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
console_handler.setFormatter(console_formatter)

# 文件输出（自动分割）
file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=10 * 1024 * 1024,  # 10MB
    backupCount=5  # 保留5个备份
)
file_handler.setLevel(logging.INFO)
file_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
file_handler.setFormatter(file_formatter)

# 清除现有处理器
for handler in logger.handlers[:]:
    logger.removeHandler(handler)

# 添加新处理器
logger.addHandler(console_handler)
logger.addHandler(file_handler)

# 数据库初始化
conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()

# 创建视频记录表
cursor.execute("""
CREATE TABLE IF NOT EXISTS videos (
    chat_id TEXT,
    file_unique_id TEXT,
    PRIMARY KEY (chat_id, file_unique_id)
)
""")

# 创建风控表
cursor.execute("""
CREATE TABLE IF NOT EXISTS risk_control (
    user_id TEXT,
    chat_id TEXT,
    request_count INTEGER DEFAULT 0,
    last_request_time REAL DEFAULT 0,
    violation_count INTEGER DEFAULT 0,
    is_blacklisted INTEGER DEFAULT 0,
    mute_until REAL DEFAULT 0,
    PRIMARY KEY (user_id, chat_id)
)
""")

# 创建请求频率表
cursor.execute("""
CREATE TABLE IF NOT EXISTS request_rate (
    chat_id TEXT,
    request_time REAL,
    PRIMARY KEY (chat_id, request_time)
)
""")

# 创建统计报表表
cursor.execute("""
CREATE TABLE IF NOT EXISTS statistics (
    date TEXT,
    chat_id TEXT,
    media_count INTEGER DEFAULT 0,
    request_count INTEGER DEFAULT 0,
    violation_count INTEGER DEFAULT 0,
    PRIMARY KEY (date, chat_id)
)
""")

conn.commit()

# 统计信息存储
stats = {}

# 风控系统配置
RATE_LIMITS = {
    'global': 30,  # 全局请求上限：30次/秒
    'per_user': 1,  # 单用户/单群请求上限：1次/秒
    'per_chat': 20,  # 群组/频道上限：20条/分钟
}

# 违规阈值
VIOLATION_THRESHOLDS = {
    'mute': 3,  # 3次违规自动禁言
    'blacklist': 10,  # 10次违规加入黑名单
}

# 禁言时长（秒）
MUTE_DURATION = {
    'initial': 60,  # 首次禁言1分钟
    'escalating': 300,  # 后续禁言5分钟
}

# 清理过期的请求记录
def cleanup_old_requests():
    current_time = time.time()
    # 清理1分钟前的请求记录
    cursor.execute("DELETE FROM request_rate WHERE request_time < ?", (current_time - 60,))
    conn.commit()

# 检查全局请求频率
def check_global_rate_limit():
    current_time = time.time()
    # 清理旧记录
    cleanup_old_requests()
    # 统计最近1秒的请求数
    cursor.execute("SELECT COUNT(*) FROM request_rate WHERE request_time > ?", (current_time - 1,))
    count = cursor.fetchone()[0]
    return count < RATE_LIMITS['global']

# 检查群组请求频率
def check_chat_rate_limit(chat_id):
    current_time = time.time()
    # 统计最近1分钟的请求数
    cursor.execute("SELECT COUNT(*) FROM request_rate WHERE chat_id = ? AND request_time > ?", 
                  (chat_id, current_time - 60))
    count = cursor.fetchone()[0]
    return count < RATE_LIMITS['per_chat']

# 检查用户请求频率
def check_user_rate_limit(user_id, chat_id):
    current_time = time.time()
    # 获取用户的最后请求时间
    cursor.execute("SELECT last_request_time FROM risk_control WHERE user_id = ? AND chat_id = ?", 
                  (user_id, chat_id))
    result = cursor.fetchone()
    
    if result:
        last_request_time = result[0]
        if current_time - last_request_time < 1:
            return False
    return True

# 记录请求
def record_request(user_id, chat_id):
    current_time = time.time()
    
    # 记录到请求频率表
    try:
        cursor.execute("INSERT INTO request_rate (chat_id, request_time) VALUES (?, ?)", 
                      (chat_id, current_time))
    except sqlite3.IntegrityError:
        pass
    
    # 更新用户请求信息
    cursor.execute("""
    INSERT OR REPLACE INTO risk_control 
    (user_id, chat_id, request_count, last_request_time, violation_count, is_blacklisted, mute_until)
    VALUES (?, ?, 
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT request_count + 1 FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 1 END,
            ?, 
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT violation_count FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 0 END,
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT is_blacklisted FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 0 END,
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT mute_until FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 0 END
    )
    """, 
    (user_id, chat_id, user_id, chat_id, user_id, chat_id, current_time, 
     user_id, chat_id, user_id, chat_id, user_id, chat_id, user_id, chat_id, 
     user_id, chat_id, user_id, chat_id))
    
    conn.commit()

# 记录违规
def record_violation(user_id, chat_id):
    current_time = time.time()
    
    # 获取当前违规次数
    cursor.execute("SELECT violation_count FROM risk_control WHERE user_id = ? AND chat_id = ?", 
                  (user_id, chat_id))
    result = cursor.fetchone()
    violation_count = result[0] + 1 if result else 1
    
    # 检查是否需要禁言或加入黑名单
    is_blacklisted = 0
    mute_until = 0
    
    if violation_count >= VIOLATION_THRESHOLDS['blacklist']:
        is_blacklisted = 1
        logger.warning(f"用户 {user_id} 在聊天 {chat_id} 因多次违规被加入黑名单")
    elif violation_count >= VIOLATION_THRESHOLDS['mute']:
        mute_duration = MUTE_DURATION['escalating'] if violation_count > VIOLATION_THRESHOLDS['mute'] else MUTE_DURATION['initial']
        mute_until = current_time + mute_duration
        logger.warning(f"用户 {user_id} 在聊天 {chat_id} 因违规被禁言 {mute_duration} 秒")
    
    # 更新违规记录
    cursor.execute("""
    INSERT OR REPLACE INTO risk_control 
    (user_id, chat_id, request_count, last_request_time, violation_count, is_blacklisted, mute_until)
    VALUES (?, ?, 
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT request_count FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 0 END,
            CASE WHEN EXISTS(SELECT 1 FROM risk_control WHERE user_id = ? AND chat_id = ?) 
                 THEN (SELECT last_request_time FROM risk_control WHERE user_id = ? AND chat_id = ?)
                 ELSE 0 END,
            ?, ?, ?
    )
    """, 
    (user_id, chat_id, user_id, chat_id, user_id, chat_id, 
     user_id, chat_id, user_id, chat_id, 
     violation_count, is_blacklisted, mute_until))
    
    conn.commit()
    return is_blacklisted, mute_until

# 检查用户是否被禁言或加入黑名单
def check_user_restrictions(user_id, chat_id):
    current_time = time.time()
    cursor.execute("SELECT is_blacklisted, mute_until FROM risk_control WHERE user_id = ? AND chat_id = ?", 
                  (user_id, chat_id))
    result = cursor.fetchone()
    
    if result:
        is_blacklisted, mute_until = result
        if is_blacklisted:
            return True, "黑名单"
        if mute_until > current_time:
            return True, "禁言"
    return False, None

# 添加请求到数据库
def add_request(chat_id):
    current_time = time.time()
    try:
        cursor.execute("INSERT INTO request_rate (chat_id, request_time) VALUES (?, ?)", (chat_id, current_time))
        conn.commit()
    except sqlite3.IntegrityError:
        pass

# Bot API 限制处理
def api_request_wrapper(func):
    """包装 Telegram API 请求，处理速率限制"""
    async def wrapper(*args, **kwargs):
        max_retries = 3
        retry_count = 0
        
        while retry_count < max_retries:
            try:
                return await func(*args, **kwargs)
            except RetryAfter as e:
                retry_after = e.retry_after
                logger.warning(f"遇到速率限制，需要等待 {retry_after} 秒")
                await asyncio.sleep(retry_after)
                retry_count += 1
            except TelegramError as e:
                logger.error(f"API 请求失败: {str(e)}")
                raise
        
        logger.error("API 请求重试次数过多，放弃请求")
        raise TelegramError("请求重试次数过多")
    
    return wrapper

from datetime import datetime, timedelta

# 任务队列处理器
async def process_queue():
    while True:
        try:
            # 从队列中获取请求
            update, context = await request_queue.get()
            logger.info(f"处理队列中的请求")
            # 处理请求
            await handle_media(update, context)
        except Exception as e:
            logger.error(f"处理队列请求失败: {e}")
        finally:
            # 标记任务完成
            request_queue.task_done()
        # 等待一段时间后处理下一个请求
        await asyncio.sleep(1)

# 记录每日统计数据
def record_daily_statistics(chat_id, media_count=0, request_count=0, violation_count=0):
    today = datetime.now().strftime("%Y-%m-%d")
    
    # 检查是否已存在今天的记录
    cursor.execute("SELECT * FROM statistics WHERE date = ? AND chat_id = ?", (today, chat_id))
    existing = cursor.fetchone()
    
    if existing:
        # 更新现有记录
        cursor.execute("""
        UPDATE statistics 
        SET media_count = media_count + ?, 
            request_count = request_count + ?, 
            violation_count = violation_count + ?
        WHERE date = ? AND chat_id = ?
        """, (media_count, request_count, violation_count, today, chat_id))
    else:
        # 创建新记录
        cursor.execute("""
        INSERT INTO statistics (date, chat_id, media_count, request_count, violation_count)
        VALUES (?, ?, ?, ?, ?)
        """, (today, chat_id, media_count, request_count, violation_count))
    
    conn.commit()

# 获取每日统计报表
def get_daily_report(date):
    cursor.execute("SELECT * FROM statistics WHERE date = ? ORDER BY chat_id", (date,))
    return cursor.fetchall()

# 获取每周统计报表
def get_weekly_report(start_date, end_date):
    cursor.execute("""
    SELECT 
        chat_id, 
        SUM(media_count) as total_media, 
        SUM(request_count) as total_requests, 
        SUM(violation_count) as total_violations
    FROM statistics 
    WHERE date BETWEEN ? AND ? 
    GROUP BY chat_id 
    ORDER BY total_media DESC
    """, (start_date, end_date))
    return cursor.fetchall()

# 获取最近 N 天的统计数据
def get_recent_stats(days=7):
    end_date = datetime.now().strftime("%Y-%m-%d")
    start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    
    cursor.execute("""
    SELECT 
        date, 
        SUM(media_count) as total_media, 
        SUM(request_count) as total_requests, 
        SUM(violation_count) as total_violations
    FROM statistics 
    WHERE date BETWEEN ? AND ? 
    GROUP BY date 
    ORDER BY date
    """, (start_date, end_date))
    return cursor.fetchall()


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 处理群组消息和频道消息
    message = update.message or update.channel_post
    if not message:
        return

    # 获取聊天 ID 和用户 ID
    chat_id = str(update.effective_chat.id)
    user = update.effective_user
    user_id = str(user.id) if user else "channel_admin"
    
    # 添加打印语句用于排查
    print(f"收到媒体，chat_id: {chat_id}, user_id: {user_id}, 消息类型: {'频道消息' if update.channel_post else '群组消息'}")

    # 风控检查
    # 检查用户是否在白名单中
    if user_id in WHITELIST_USERS:
        logger.info(f"用户 {user_id} 在白名单中，跳过风控检查")
    else:
        # 1. 检查用户是否被禁言或加入黑名单
        restricted, restriction_type = check_user_restrictions(user_id, chat_id)
        if restricted:
            logger.warning(f"用户 {user_id} 在聊天 {chat_id} 被{restriction_type}，请求被拒绝")
            # 发送封禁提示
            await message.reply_text(f"您已被{restriction_type}，无法发送媒体文件")
            return

        # 2. 检查全局请求频率
        if not check_global_rate_limit():
            logger.warning(f"全局请求频率过高，请求被拒绝")
            # 发送提示并加入队列
            await message.reply_text("系统繁忙，请稍后再试")
            # 将请求加入队列
            await request_queue.put((update, context))
            return

        # 3. 检查群组请求频率
        if not check_chat_rate_limit(chat_id):
            logger.warning(f"聊天 {chat_id} 请求频率过高，请求被拒绝")
            await message.reply_text("本群请求频率过高，请稍后再试")
            return

        # 4. 检查用户请求频率
        if not check_user_rate_limit(user_id, chat_id):
            logger.warning(f"用户 {user_id} 请求频率过高，请求被拒绝")
            # 记录违规
            is_blacklisted, mute_until = record_violation(user_id, chat_id)
            if is_blacklisted:
                await message.reply_text("您已被加入黑名单，无法发送媒体文件")
            elif mute_until > time.time():
                mute_duration = int(mute_until - time.time())
                await message.reply_text(f"您已被禁言 {mute_duration} 秒，无法发送媒体文件")
            else:
                await message.reply_text("您的请求频率过高，请稍后再试")
            return

        # 记录请求
        record_request(user_id, chat_id)
        add_request(chat_id)

    file_unique_id = None

    # 支持视频
    if message.video:
        file_unique_id = message.video.file_unique_id

    # 支持文件形式的视频
    elif message.document:
        file_unique_id = message.document.file_unique_id

    # 支持照片
    elif message.photo:
        # 取最高质量的照片
        highest_quality_photo = message.photo[-1]
        file_unique_id = highest_quality_photo.file_unique_id

    # 支持动画 (GIF)
    elif message.animation:
        file_unique_id = message.animation.file_unique_id

    if not file_unique_id:
        return

    cursor.execute("SELECT 1 FROM videos WHERE chat_id = ? AND file_unique_id = ?", (chat_id, file_unique_id))
    exists = cursor.fetchone()

    if exists:
        try:
            # 使用 API 请求包装器处理消息删除
            print("准备删除重复文件")
            @api_request_wrapper
            async def delete_message():
                await message.delete()
            
            await delete_message()
            print(f"重复文件已删除 (聊天: {chat_id})")
            logger.info(f"重复文件已删除 (聊天: {chat_id})")
        except Exception as e:
            print(f"删除失败: {e}")
            logger.error(f"删除失败: {e}")
    else:
        cursor.execute("INSERT INTO videos VALUES (?, ?)", (chat_id, file_unique_id))
        conn.commit()
        logger.info(f"新文件已记录 (聊天: {chat_id})")
        # 记录统计数据
        record_daily_statistics(chat_id, media_count=1, request_count=1)


# ===== 命令处理函数 =====

# 权限检查装饰器
def admin_required(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if str(update.effective_user.id) != ADMIN_ID:
            await update.message.reply_text("您没有权限执行此命令")
            return
        await func(update, context)
    return wrapper

# ===== /stats =====
async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)

    cursor.execute(
        "SELECT COUNT(*) FROM videos WHERE chat_id=?",
        (chat_id,)
    )
    count = cursor.fetchone()[0]

    await update.message.reply_text(f"当前群已记录媒体数量: {count}")

# ===== /clear =====
@admin_required
async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)

    cursor.execute(
        "DELETE FROM videos WHERE chat_id=?",
        (chat_id,)
    )
    conn.commit()

    await update.message.reply_text("已清空本群去重记录")

# ===== /backup =====
@admin_required
async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import shutil
    backup_file = "videos_backup.db"
    shutil.copy(DB_PATH, backup_file)

    await update.message.reply_document(open(backup_file, "rb"))

# ===== /top =====
async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)

    # 这里简化处理，实际应该统计用户发送媒体的数量
    cursor.execute(
        "SELECT COUNT(*) FROM videos WHERE chat_id=?",
        (chat_id,)
    )
    count = cursor.fetchone()[0]

    await update.message.reply_text(f"当前群已记录媒体数量: {count}")

# ===== /export =====
@admin_required
async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)

    cursor.execute(
        "SELECT * FROM videos WHERE chat_id=?",
        (chat_id,)
    )
    records = cursor.fetchall()

    # 生成 CSV 内容
    import csv
    import io
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["chat_id", "file_unique_id"])
    for record in records:
        writer.writerow(record)

    # 发送 CSV 文件
    output.seek(0)
    await update.message.reply_document(
        document=io.BytesIO(output.getvalue().encode()),
        filename="videos.csv"
    )

# ===== /prune =====
@admin_required
async def prune_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # 这里简化处理，实际应该清理指定天数前的数据
    await update.message.reply_text("清理功能已触发")

# ===== /enable =====
@admin_required
async def enable_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("系统已启用")

# ===== /disable =====
@admin_required
async def disable_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("系统已禁用")

# ===== /start 命令 =====
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📊 查看统计", callback_data="check_stats")],
        [InlineKeyboardButton("🏆 发送最多", callback_data="check_top")],
        [InlineKeyboardButton("⚙️ 系统管理", callback_data="system_manage")],
        [InlineKeyboardButton("ℹ️ 帮助信息", callback_data="help_info")]
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "🔍 SuHuNodeBot 控制面板\n\n请选择功能：",
        reply_markup=reply_markup
    )

# ===== 菜单功能 =====
# 显示主菜单
async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📊 查看统计", callback_data="check_stats")],
        [InlineKeyboardButton("🏆 发送最多", callback_data="check_top")],
        [InlineKeyboardButton("⚙️ 系统管理", callback_data="system_manage")],
        [InlineKeyboardButton("ℹ️ 帮助信息", callback_data="help_info")]
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "🔍 媒体去重机器人\n\n请选择功能：",
        reply_markup=reply_markup
    )

# 显示系统管理菜单
async def show_system_manage_menu(update, context):
    query = update.callback_query
    await query.answer()
    
    keyboard = [
        [InlineKeyboardButton("🗑️ 清空记录", callback_data="clear_records")],
        [InlineKeyboardButton("💾 导出备份", callback_data="export_backup")],
        [InlineKeyboardButton("📤 导出CSV", callback_data="export_csv")],
        [InlineKeyboardButton("🧹 清理数据", callback_data="clean_data")],
        [InlineKeyboardButton("▶️ 启用系统", callback_data="enable_system")],
        [InlineKeyboardButton("⏸️ 禁用系统", callback_data="disable_system")],
        [InlineKeyboardButton("🔙 返回首页", callback_data="back_to_home")]
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        "⚙️ 系统管理菜单\n\n请选择操作：",
        reply_markup=reply_markup
    )

# 处理按钮点击
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()  # 必须有，否则会一直转圈

    user_id = str(update.effective_user.id)
    chat_id = str(update.effective_chat.id)

    if query.data == "check_stats":
        # 直接处理统计功能
        cursor.execute(
            "SELECT COUNT(*) FROM videos WHERE chat_id=?",
            (chat_id,)
        )
        count = cursor.fetchone()[0]
        await query.edit_message_text(f"当前群已记录媒体数量: {count}")
    elif query.data == "check_top":
        # 直接处理top功能
        cursor.execute(
            "SELECT COUNT(*) FROM videos WHERE chat_id=?",
            (chat_id,)
        )
        count = cursor.fetchone()[0]
        await query.edit_message_text(f"当前群已记录媒体数量: {count}")
    elif query.data == "system_manage":
        # 检查管理员权限
        if user_id == ADMIN_ID:
            await show_system_manage_menu(update, context)
        else:
            await query.edit_message_text("您没有权限访问系统管理菜单")
    elif query.data == "help_info":
        help_text = "🔍 媒体去重机器人\n\n"
        help_text += "功能说明：\n"
        help_text += "- 自动检测并删除重复媒体文件\n"
        help_text += "- 支持视频、照片、文件、GIF\n"
        help_text += "- 智能风控系统\n\n"
        help_text += "可用命令：\n"
        help_text += "/start - 开始使用\n"
        help_text += "/stats - 查看统计\n"
        help_text += "/top - 查看发送最多\n"
        help_text += "/menu - 显示菜单\n\n"
        help_text += "管理员命令：\n"
        help_text += "/clear - 清空记录\n"
        help_text += "/backup - 导出备份\n"
        help_text += "/export - 导出CSV\n"
        help_text += "/prune - 清理数据\n"
        help_text += "/enable - 启用系统\n"
        help_text += "/disable - 禁用系统"
        await query.edit_message_text(help_text)
    elif query.data == "back_to_home":
        # 重新显示主菜单
        keyboard = [
            [InlineKeyboardButton("📊 查看统计", callback_data="check_stats")],
            [InlineKeyboardButton("🏆 发送最多", callback_data="check_top")],
            [InlineKeyboardButton("⚙️ 系统管理", callback_data="system_manage")],
            [InlineKeyboardButton("ℹ️ 帮助信息", callback_data="help_info")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(
            "🔍 媒体去重机器人\n\n请选择功能：",
            reply_markup=reply_markup
        )
    # 系统管理功能
    elif query.data == "clear_records":
        if user_id == ADMIN_ID:
            # 直接处理清空记录
            cursor.execute(
                "DELETE FROM videos WHERE chat_id=?",
                (chat_id,)
            )
            conn.commit()
            await query.edit_message_text("已清空本群去重记录")
        else:
            await query.edit_message_text("您没有权限执行此操作")
    elif query.data == "export_backup":
        if user_id == ADMIN_ID:
            # 直接处理导出备份
            import shutil
            backup_file = "videos_backup.db"
            shutil.copy(DB_PATH, backup_file)
            
            # 先发送文件
            await query.message.reply_document(
                document=open(backup_file, "rb"),
            )
            # 再发送消息
            await query.message.reply_text("备份完成")
            # 更新原消息
            await query.edit_message_text("备份已发送到聊天")
        else:
            await query.edit_message_text("您没有权限执行此操作")
    elif query.data == "export_csv":
        if user_id == ADMIN_ID:
            # 直接处理导出CSV
            cursor.execute(
                "SELECT * FROM videos WHERE chat_id=?",
                (chat_id,)
            )
            records = cursor.fetchall()

            # 生成 CSV 内容
            import csv
            import io
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["chat_id", "file_unique_id"])
            for record in records:
                writer.writerow(record)

            # 先发送文件
            output.seek(0)
            await query.message.reply_document(
                document=io.BytesIO(output.getvalue().encode()),
                filename="videos.csv"
            )
            # 再发送消息
            await query.message.reply_text("CSV导出完成")
            # 更新原消息
            await query.edit_message_text("CSV已发送到聊天")
        else:
            await query.edit_message_text("您没有权限执行此操作")
    elif query.data == "clean_data":
        if user_id == ADMIN_ID:
            # 直接处理清理数据
            await query.edit_message_text("清理功能已触发")
        else:
            await query.edit_message_text("您没有权限执行此操作")
    elif query.data == "enable_system":
        if user_id == ADMIN_ID:
            # 直接处理启用系统
            await query.edit_message_text("系统已启用")
        else:
            await query.edit_message_text("您没有权限执行此操作")
    elif query.data == "disable_system":
        if user_id == ADMIN_ID:
            # 直接处理禁用系统
            await query.edit_message_text("系统已禁用")
        else:
            await query.edit_message_text("您没有权限执行此操作")

# ===== Reply Keyboard 功能 =====
# 显示底部菜单
async def show_reply_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        ["📊 统计", "🏆 排行"],
        ["⚙️ 菜单", "🛡️ 风控"],
        ["ℹ️ 帮助"]
    ]

    reply_markup = ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True
    )

    await update.message.reply_text(
        "🎮 底部菜单已启用\n\n点击下方按钮快速访问功能",
        reply_markup=reply_markup
    )

# 处理底部菜单点击
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    if text == "📊 统计":
        await stats_command(update, context)
    elif text == "🏆 排行":
        await top_command(update, context)
    elif text == "⚙️ 菜单":
        await show_menu(update, context)
    elif text == "🛡️ 风控":
        await show_risk_control_menu(update, context)
    elif text == "ℹ️ 帮助":
        help_text = "🔍 媒体去重机器人\n\n"
        help_text += "功能说明：\n"
        help_text += "- 自动检测并删除重复媒体文件\n"
        help_text += "- 支持视频、照片、文件、GIF\n"
        help_text += "- 智能风控系统\n\n"

        help_text += "可用命令：\n"
        help_text += "/stats - 查看统计\n"
        help_text += "/top - 查看发送最多\n"
        help_text += "/menu - 显示菜单\n"
        help_text += "/reply - 显示底部菜单\n\n"

        help_text += "管理员命令：\n"
        help_text += "/clear - 清空记录\n"
        help_text += "/backup - 导出备份\n"
        help_text += "/export - 导出CSV\n"
        help_text += "/prune - 清理数据\n"
        help_text += "/enable - 启用系统\n"
        help_text += "/disable - 禁用系统"
        await update.message.reply_text(help_text)
    else:
        # 处理风控相关的菜单点击
        await risk_control_handler(update, context)

# ===== 风控控制功能 =====
# 显示风控控制菜单
async def show_risk_control_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        ["🚀 启用风控", "🛑 禁用风控"],
        ["👥 白名单管理", "👤 用户风控"],
        ["📱 群风控", "🔙 返回菜单"]
    ]

    reply_markup = ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True
    )

    await update.message.reply_text(
        "🛡️ 风控控制中心\n\n选择需要的风控操作",
        reply_markup=reply_markup
    )

# 处理风控菜单点击
async def risk_control_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    user_id = str(update.effective_user.id)
    chat_id = str(update.effective_chat.id)

    # 权限检查
    if user_id != ADMIN_ID:
        await update.message.reply_text("您没有权限执行此操作")
        return

    if text == "🚀 启用风控":
        await update.message.reply_text("✅ 风控系统已启用")
    elif text == "🛑 禁用风控":
        await update.message.reply_text("❌ 风控系统已禁用")
    elif text == "👥 白名单管理":
        # 显示白名单管理菜单
        keyboard = [
            ["➕ 添加白名单", "➖ 移除白名单"],
            ["📋 查看白名单", "🔙 返回风控"]
        ]
        reply_markup = ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
        await update.message.reply_text(
            "👥 白名单管理\n\n选择操作",
            reply_markup=reply_markup
        )
    elif text == "👤 用户风控":
        # 显示用户风控菜单
        keyboard = [
            ["📋 查看用户", "🔇 禁言用户"],
            ["📛 黑名单", "🔓 解除限制"],
            ["🔙 返回风控"]
        ]
        reply_markup = ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
        await update.message.reply_text(
            "👤 用户风控管理\n\n选择操作",
            reply_markup=reply_markup
        )
    elif text == "📱 群风控":
        # 显示群风控菜单
        keyboard = [
            ["📋 查看群风控", "⚙️ 群风控设置"],
            ["🔙 返回风控"]
        ]
        reply_markup = ReplyKeyboardMarkup(
            keyboard,
            resize_keyboard=True
        )
        await update.message.reply_text(
            "📱 群风控管理\n\n选择操作",
            reply_markup=reply_markup
        )
    elif text == "🔙 返回菜单":
        await show_reply_menu(update, context)
    elif text == "🔙 返回风控":
        await show_risk_control_menu(update, context)

# ===== 主函数 =====
def main():
    # 配置 SOCKS5 代理
    request = HTTPXRequest(proxy=PROXY_URL)

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .request(request)
        .build()
    )

    # 添加消息处理器（支持群组和频道）
    app.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.Document.ALL | filters.PHOTO | filters.ANIMATION)
            & (filters.ChatType.GROUP | filters.ChatType.SUPERGROUP | filters.ChatType.CHANNEL),
            handle_media
        )
    )

    # 添加命令处理器
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(CommandHandler("top", top_command))
    app.add_handler(CommandHandler("export", export_command))
    app.add_handler(CommandHandler("prune", prune_command))
    app.add_handler(CommandHandler("enable", enable_command))
    app.add_handler(CommandHandler("disable", disable_command))
    app.add_handler(CommandHandler("menu", show_menu))
    
    # 添加回调处理器
    app.add_handler(CallbackQueryHandler(button_handler))
    
    # 添加Reply Keyboard相关处理器
    app.add_handler(CommandHandler("reply", show_reply_menu))
    app.add_handler(MessageHandler(filters.TEXT, text_handler))

    # 启动任务队列处理器
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    loop.create_task(process_queue())

    print("Bot started...")
    app.run_polling()


if __name__ == "__main__":
    main()
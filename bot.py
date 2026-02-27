import sqlite3
import logging
import os
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.request import HTTPXRequest

# 加载环境变量
load_dotenv()

# ====== 配置区 ======
TOKEN = os.getenv("TOKEN")
PROXY_URL = os.getenv("PROXY_URL")
DB_PATH = os.getenv("DB_PATH", "videos.db")
# ====================

logging.basicConfig(level=logging.INFO)

# 数据库初始化
conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS videos (
    file_unique_id TEXT PRIMARY KEY
)
""")
conn.commit()


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    file_unique_id = None

    # 支持视频
    if message.video:
        file_unique_id = message.video.file_unique_id

    # 支持文件形式的视频
    elif message.document:
        file_unique_id = message.document.file_unique_id

    if not file_unique_id:
        return

    cursor.execute("SELECT 1 FROM videos WHERE file_unique_id = ?", (file_unique_id,))
    exists = cursor.fetchone()

    if exists:
        try:
            await message.delete()
            logging.info("重复文件已删除")
        except Exception as e:
            logging.error(f"删除失败: {e}")
    else:
        cursor.execute("INSERT INTO videos VALUES (?)", (file_unique_id,))
        conn.commit()
        logging.info("新文件已记录")


def main():
    # 配置 SOCKS5 代理
    request = HTTPXRequest(proxy=PROXY_URL)

    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .request(request)
        .build()
    )

    app.add_handler(
        MessageHandler(
            filters.VIDEO | filters.Document.ALL,
            handle_media
        )
    )

    print("Bot started...")
    app.run_polling()


if __name__ == "__main__":
    main()

FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir qrcode pillow

COPY . /app

ENV PYTHONUNBUFFERED=1
EXPOSE 8777
CMD ["python", "-u", "tg_seller_bot.py"]

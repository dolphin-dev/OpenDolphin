FROM python:3.12-slim
ENV TZ=Asia/Tokyo PYTHONUNBUFFERED=1
WORKDIR /app
COPY bridge.py .
VOLUME ["/data"]
CMD ["python", "bridge.py"]

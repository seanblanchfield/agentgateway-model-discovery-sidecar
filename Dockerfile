FROM python:3.13-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY sync.py ./sync.py
USER 65532:65532
ENTRYPOINT ["python", "/app/sync.py"]
CMD ["--watch"]

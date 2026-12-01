FROM python:3.12-slim
RUN useradd --uid 65532 --no-create-home --shell /usr/sbin/nologin app
COPY controller.py /app/controller.py
USER 65532
CMD ["python3", "-u", "/app/controller.py"]

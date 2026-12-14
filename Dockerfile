FROM python:3.12-slim
WORKDIR /app
COPY keeper.py /app/keeper.py
EXPOSE 8000
CMD ["python3", "-u", "/app/keeper.py"]
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py curriculum.py ./

# база и записи создаются при работе; папка должна быть доступна на запись
RUN mkdir -p records

CMD ["python", "bot.py"]

FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends openssh-client iputils-ping && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 8080

CMD ["python", "-m", "app.api"]

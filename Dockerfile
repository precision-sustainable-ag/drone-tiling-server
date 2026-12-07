FROM python:3.14-bookworm
ENV PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY main.py ./
# Internal service only; same-allocation network design still needs validation.
CMD ["python", "main.py"]

FROM python:3.11-slim

WORKDIR /app
COPY finpay_pipeline/requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt
RUN mkdir -p /app/finpay_pipeline/cell_format /app/finpay_pipeline/migrations \
    /app/finpay_pipeline/queries /app/finpay_pipeline_grist
COPY finpay_pipeline/*.py /app/finpay_pipeline/
COPY finpay_pipeline/cell_format/*.py /app/finpay_pipeline/cell_format/
COPY finpay_pipeline/migrations/*.sql /app/finpay_pipeline/migrations/
COPY finpay_pipeline/queries/*.sql /app/finpay_pipeline/queries/
COPY finpay_pipeline_grist/*.py /app/finpay_pipeline_grist/
RUN python -m finpay_pipeline_grist.source_overlay /app/finpay_pipeline
ENV PYTHONPATH=/app

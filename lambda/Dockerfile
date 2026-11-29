FROM public.ecr.aws/lambda/python:3.12

COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r requirements.txt

ENV ANONYMIZED_TELEMETRY=False \
    CHROMA_TELEMETRY_IMPL=chromadb.telemetry.product.posthog.Posthog \
    HOME=/tmp

COPY src/ ${LAMBDA_TASK_ROOT}/

CMD ["handler.lambda_handler"]

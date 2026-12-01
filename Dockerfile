# Use Python 3.12 slim image
FROM python:3.12-slim

# Verify Python version at build time
RUN python --version

# Set working directory
WORKDIR /app

# Deployed images run in production mode (a host env var still overrides this)
ENV ENVIRONMENT=production

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Create logs directory
RUN mkdir -p logs

# Expose port
EXPOSE 8000

# Run the application
# Hosts such as Render and Railway assign PORT; 8000 is the local default
CMD ["sh", "-c", "exec uvicorn api:app --host 0.0.0.0 --port ${PORT:-8000}"]

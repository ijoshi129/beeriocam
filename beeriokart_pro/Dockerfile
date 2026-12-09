FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app files
COPY . .

# Create data and image directories
RUN mkdir -p /app/data /app/static/img/tracks

# Expose port
EXPOSE 5001

# Start: fetch missing images first, then run app
CMD python fetch_images.py && python app.py

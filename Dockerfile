FROM python:3.13-slim

COPY requirements-garmin.txt /tmp/
RUN pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements-garmin.txt

COPY --chmod=755 activity_soundtrack.py /usr/local/bin/activity-soundtrack
# The name before version 1.6.
RUN ln -s activity-soundtrack /usr/local/bin/strava-soundtrack

ARG VERSION=dev
ENV PYTHONDONTWRITEBYTECODE=1 ACTIVITY_SOUNDTRACK_VERSION=$VERSION
USER 1000:1000
ENTRYPOINT ["activity-soundtrack"]
CMD ["run"]

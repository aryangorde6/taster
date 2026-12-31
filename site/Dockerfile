# Use the repository root as the build context.
FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d
WORKDIR /app
ENV HOST=0.0.0.0 PYTHONDONTWRITEBYTECODE=1
COPY src/taster/__init__.py src/taster/agent.py src/taster/instead.py src/taster/checks.py src/taster/services.py src/taster/produck.py src/taster/router.py src/taster/trial.py src/taster/project.py src/taster/versions.py src/taster/kinds.py src/taster/semver.py src/taster/npm.py src/taster/hook.js src/taster/direct.py src/taster/
COPY site/server.py site/index.html site/style.css site/app.js site/desk.svg site/lid.svg site/
COPY site/fonts/ site/fonts/
COPY site/recorded/ site/recorded/
USER 65532:65532
EXPOSE 8080
CMD ["python", "site/server.py"]

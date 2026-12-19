# Claude Web API Gateway

FastAPI service that exposes a simple HTTP API on top of a pool of browser sessions, with rotation, health checks and concurrency control (Playwright/stealth).

## Features
- Session pool with round-robin rotation and cooldowns
- Playwright-driven browser manager with stealth tweaks
- FastAPI endpoints with request queueing
- Docker-ready

## Tech stack
Python, FastAPI, Playwright, Docker

## Setup
```bash
pip install -r requirements.txt   # if present
cp .env.example .env              # then fill in your own values
```

> All credentials, user data and session files are intentionally excluded. Configure everything through environment variables.

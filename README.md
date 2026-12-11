 <div align="center">
  <img src="app/static/assets/recora-mark.svg" width="76" alt="RECORA logo" />

  <h1>RECORA — Interactive Demo</h1>

  <p><strong>Your lecture, kept together.</strong></p>
  <p>The public, interactive showcase of RECORA.</p>

  <p>
    <a href="https://projects.lopix.dev/live/recora-demo/"><img src="https://img.shields.io/badge/LIVE_DEMO-285B46?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Live Demo" /></a>
    <a href="https://github.com/LOPIXdev/recora"><img src="https://img.shields.io/badge/MAIN_REPOSITORY-30363D?style=for-the-badge&logo=github&logoColor=white" alt="Main Repository" /></a>
    <a href="https://projects.lopix.dev/recora"><img src="https://img.shields.io/badge/PROJECT_SHOWCASE-466F5C?style=for-the-badge&logo=readme&logoColor=white" alt="Project Showcase" /></a>
  </p>
</div>

---

## About

RECORA transforms long lecture and meeting recordings into structured,
transcription-ready media packages through conditional audio normalization,
silence-aware segmentation, timestamp-aligned visuals and structured exports.

This repository contains the standalone public demonstration, powered by the
original RECORA processing engine and adapted for hosted usage.

## Demo Environment

- Real audio processing with FFmpeg and FastAPI.
- Built-in synthetic sample lecture.
- Restricted uploads and isolated visitor sessions.
- Temporary media storage and automatic session expiration.
- Docker deployment on Render, routed through Cloudflare.

The hosted demo has resource limits and may experience a cold start.
Only upload media you have permission to share. Avoid confidential recordings.

## Original Project

For the complete product documentation, architecture, engineering decisions,
development history and local installation instructions, visit the
[main RECORA repository](https://github.com/LOPIXdev/recora).

---

<div align="center">
  <sub>Designed and developed by <a href="https://github.com/LOPIXdev">LOPIX</a>.</sub>
</div>

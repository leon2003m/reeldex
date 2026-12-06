import uvicorn

if __name__ == "__main__":
    uvicorn.run("reeldex_asr.app:create_app", factory=True, host="0.0.0.0", port=9000,
                log_level="info", timeout_keep_alive=75)

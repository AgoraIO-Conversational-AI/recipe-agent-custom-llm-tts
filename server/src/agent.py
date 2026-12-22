"""
Agent — Custom LLM-TTS Recipe

High-level API for managing Agora Conversational AI Agents whose LLM stage
returns AUDIO directly (output_modalities=["audio"]), bypassing TTS.

The agent uses the CustomLLM vendor pointed at your own OpenAI-compatible
audio endpoint, mounted at `/audio` in this same backend (see
server/src/llm.py). Agora cloud calls that endpoint and plays the returned
PCM audio straight to the user over RTC — there is no TTS step.
"""
import logging
import os
from typing import Any, Dict

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import CustomLLM, DeepgramSTT, MiniMaxTTS

logger = logging.getLogger("uvicorn.error")

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

# v3 turn detection: voice activity detection for the start and end of speech.
TURN_DETECTION: Dict[str, Any] = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}

AUDIO_AGENT_PROMPT = """You are a helpful AI assistant that responds with audio. \
Keep responses brief and conversational."""


class Agent:
    """
    High-level wrapper for Agora Conversational AI Agent with audio output.

    The key difference from the quickstart is the LLM stage: this uses the
    CustomLLM vendor with `output_modalities=["audio"]`, pointed at your own
    OpenAI-compatible audio endpoint (mounted at /audio/chat/completions).
    Agora cloud calls that endpoint and plays the returned PCM audio directly
    over RTC — there is no TTS step.

    IMPORTANT: The custom LLM URL must be publicly accessible for the Agora
    Conversational AI Engine (cloud) to reach it. For local development, use
    a tunnel (ngrok, Cloudflare Tunnel) or GitHub Codespaces with public ports.
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv(
            "AGENT_GREETING",
            "Hi there! I'm a custom audio agent.",
        )

        # Custom LLM configuration.
        # CUSTOM_LLM_URL is the FULL OpenAI-compatible chat-completions URL and must be
        # PUBLICLY reachable: Agora cloud (not this backend) calls it. For local dev,
        # expose the /audio endpoint (port 8000) via ngrok and paste that URL here.
        # There is intentionally no localhost default: a localhost URL would let the
        # agent "start" while its LLM calls silently fail cloud-side.
        self.custom_llm_url = os.getenv("CUSTOM_LLM_URL")
        self.custom_llm_api_key = os.getenv("CUSTOM_LLM_API_KEY", "any-key-here")
        self.custom_llm_model = os.getenv("CUSTOM_LLM_MODEL", "audio-mock")

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        if not self.custom_llm_url:
            raise ValueError(
                "CUSTOM_LLM_URL is required (the public chat-completions URL of your "
                "custom LLM endpoint, e.g. https://<tunnel>/audio/chat/completions)"
            )

        if not self.custom_llm_api_key:
            # CustomLLM rejects a missing api_key, and base_url is only valid with a key.
            raise ValueError(
                "CUSTOM_LLM_API_KEY is required when using a custom LLM endpoint"
            )

        # The v3 Platform API routes by App ID, so no region is needed.
        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by agent_id
        self._sessions: Dict[str, Any] = {}

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
    ) -> Dict[str, Any]:
        """Start agent with Custom LLM vendor chain."""
        if not channel_name or not str(channel_name).strip():
            raise ValueError("channel_name is required and cannot be empty")
        if agent_uid <= 0:
            raise ValueError("agent_uid is required and cannot be empty")
        if user_uid <= 0:
            raise ValueError("user_uid is required and cannot be empty")
        if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
            raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
        if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
            raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")

        # ============================================================
        # KEY DIFFERENCE: CustomLLM with output_modalities=["audio"]
        # ============================================================
        # The base quickstart uses a managed text LLM + MiniMax TTS. This
        # recipe instead points the LLM stage at our own OpenAI-compatible
        # endpoint via CustomLLM AND sets output_modalities=["audio"], which
        # tells Agora cloud the endpoint returns audio directly — the PCM
        # audio from your endpoint plays straight to the user over RTC.
        # ============================================================
        llm = CustomLLM(
            base_url=self.custom_llm_url,
            api_key=self.custom_llm_api_key,
            model=self.custom_llm_model,
            output_modalities=["audio"],
            failure_message="Please wait a moment.",
            max_history=10,
        )

        # STT transcribes the user's speech into text for the LLM.
        stt = DeepgramSTT(model="nova-3", language="en")

        # A TTS vendor is still configured because a v3 cascaded pipeline
        # REQUIRES one: the SDK raises "The agent is missing TTS" and the API
        # returns 400 "agent.pipeline.tts: Field is required." without it. It is
        # effectively INERT: with output_modalities=["audio"] the LLM returns
        # audio directly, so there is no text for the TTS to synthesize and
        # Agora plays the endpoint's audio. We keep it only to satisfy the API.
        tts = MiniMaxTTS(model="speech-2.6-turbo", voice_id="English_captivating_female1")

        agora_agent = AgoraAgent(
            client=self.client,
            instructions=AUDIO_AGENT_PROMPT,
            greeting=self.greeting,
            turn_detection=TURN_DETECTION,
        )

        agora_agent = (
            agora_agent
            .with_stt(stt)
            .with_llm(llm)
            .with_tts(tts)
        )

        session = agora_agent.create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client: ultra-low-latency chorus profile
        )

        logger.info(
            "Starting Custom LLM agent channel=%s agent_uid=%s user_uid=%s llm_url=%s",
            channel_name,
            agent_uid,
            user_uid,
            self.custom_llm_url,
        )

        try:
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start Custom LLM agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session for later stop
        self._sessions[agent_id] = session

        logger.info(
            "Started Custom LLM agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
        }

    async def stop(self, agent_id: str) -> None:
        """Stop a running agent. Falls back to the stateless client path."""
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        if session:
            try:
                await session.stop()
                logger.info("Stopped agent from active session agent_id=%s", agent_id)
                return
            except Exception:
                logger.warning(
                    "Failed to stop agent from active session; falling back agent_id=%s",
                    agent_id,
                    exc_info=True,
                )

        logger.info("Stopping agent through client.stop_agent agent_id=%s", agent_id)
        await self.client.stop_agent(agent_id)

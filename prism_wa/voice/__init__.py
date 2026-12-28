"""The AI voice agent's sound and speech: nothing here touches the database or Meta (voice_agent.py and voice_worker.py do).

    audio.py       PCM helpers, a speech/silence cutter, and the track that carries the agent's voice to the caller
    providers.py   speech to text and text to speech (Sarvam, which speaks Gujarati, Hindi and Indian English)
    session.py     one phone call: answer the offer, listen, think, speak, hand over, hang up
"""

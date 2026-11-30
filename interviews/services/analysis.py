"""
AI analysis of a transcribed interview — NOT IMPLEMENTED YET.

This module fixes the contract so the rest of the feature (storage on
InterviewRecording.analysis, the detail page's placeholder panel) can be built
against it, and the real thing can drop in later without reshaping anything.

Inputs : a ready InterviewRecording (transcript, stats) plus the linked Application's
         job description and the tailored resume that was submitted, when they exist.
Output : a dict stored verbatim in InterviewRecording.analysis:

    {
      "status": "complete",
      "model_id": "<model used>",
      "questions": [{"question", "answer_summary", "feedback", "star": {...}}],
      "strengths": ["..."],
      "improvements": ["..."],
      "follow_ups": [{"promise": "...", "due": "..."}],     # things said that need action
      "company_signals": ["..."],                            # pay, team, process, next steps
    }

It should reuse resume.services.prompt_safety for the transcript (it is untrusted
text) and the user's OpenRouter or Ollama model, run from the same queue worker as
transcription, and — like the post-mortems — never state anything the transcript
does not support.
"""

PLANNED_SECTIONS = [
    'Each question you were asked, a summary of your answer, and how to strengthen it',
    'Strengths and the moments that landed well',
    'Things you promised to send or do (follow-ups)',
    'Pay, team, process and next-step details the interviewer mentioned',
    'Context for a later rejection post-mortem',
]


def analyze_recording(recording):
    raise NotImplementedError('Interview analysis is not available yet.')

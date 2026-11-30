"""
Manually-maintained pricing table for model_gym cost calculations.

*** This dict does NOT update itself. ***
Prices drift as providers change their rates. Re-check and edit this table
periodically — do not wire this up to a live pricing API.

Sources (check these directly when updating):
  - Anthropic (Claude models): https://www.anthropic.com/pricing
  - OpenRouter (gpt-oss and anything not first-party Anthropic):
    https://openrouter.ai/models

Keys must exactly match the `model_id` string passed to OpenRouter in
services/runners.py (i.e. ModelOutput.model_name), not a display name.
"""
from decimal import Decimal

# Last verified: 2026-08-28 (Sonnet 5 / Haiku 4.5 prices are Anthropic's
# first-party API rates; OpenRouter's Claude pricing normally mirrors these,
# but the gpt-oss-120b row is a placeholder — confirm the real number on
# OpenRouter's model page before trusting cost_usd on that row).
PRICING_PER_MILLION_TOKENS = {
    'anthropic/claude-sonnet-5': {
        'input_per_million': Decimal('2.00'),
        'output_per_million': Decimal('10.00'),
    },
    'anthropic/claude-haiku-4.5': {
        'input_per_million': Decimal('1.00'),
        'output_per_million': Decimal('5.00'),
    },
    # TODO: verify against https://openrouter.ai/openai/gpt-oss-120b
    'openai/gpt-oss-120b': {
        'input_per_million': Decimal('0.05'),
        'output_per_million': Decimal('0.25'),
    },
}


def calculate_cost(model_id, prompt_tokens, completion_tokens):
    """
    Returns Decimal cost in USD for one call, or Decimal('0') if the model
    isn't in PRICING_PER_MILLION_TOKENS (with a note — callers should treat
    a zero cost on a known-nonfree model as "pricing needs updating", not
    "this call was free").
    """
    pricing = PRICING_PER_MILLION_TOKENS.get(model_id)
    if pricing is None:
        return Decimal('0')

    input_cost = (Decimal(prompt_tokens) / Decimal('1000000')) * pricing['input_per_million']
    output_cost = (Decimal(completion_tokens) / Decimal('1000000')) * pricing['output_per_million']
    return (input_cost + output_cost).quantize(Decimal('0.000001'))

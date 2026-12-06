"""Conservative identity for combining the same model across providers."""

# Only strip namespaces known to identify a provider or routing service.
# Unknown namespaces, version suffixes and thinking variants stay distinct.
PROVIDERS=frozenset({'openai','anthropic','google','deepseek','openrouter',
    'opencode','opencode-go','zcode','workbuddy','azure','bedrock','vertex',
    'ollama','together','groq','fireworks'})

def model_name(raw):
    name=raw.strip() if isinstance(raw,str) else ''
    while '/' in name:
        prefix,rest=name.split('/',1)
        if prefix.casefold() not in PROVIDERS or not rest.strip():break
        name=rest.strip()
    return name

def model_key(raw):
    return model_name(raw).casefold()

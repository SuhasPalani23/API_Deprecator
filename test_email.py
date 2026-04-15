import os
from dotenv import load_dotenv
from openai import OpenAI

# Load environment variables
load_dotenv()

# Get API key
api_key = os.getenv("OPENAI_API_KEY")

if not api_key:
    raise ValueError("API key not found in .env file")

# Initialize client
client = OpenAI(api_key=api_key)

try:
    # Simple test request
    response = client.responses.create(
        model="GPT-5.4 mini",
        input="Say hello in one short sentence."
    )

    print("✅ API key works!")
    print("Response:", response.output[0].content[0].text)

except Exception as e:
    print("❌ API key test failed")
    print("Error:", str(e))
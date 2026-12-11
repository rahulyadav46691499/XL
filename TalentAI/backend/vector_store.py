import os

from dotenv import load_dotenv
from langchain_chroma import Chroma
from langchain_mistralai import MistralAIEmbeddings

load_dotenv()

# mistral-embed, 1024 dimensions (Gemini's 3072-dim vectors were re-embedded
# when Gemini was removed, 2026-12-11: Chroma refuses a vector of another size).
# Nothing searches Chroma by vector; the vectors are what
# logic.calculate_similarity compares a resume with its JD.
embeddings = MistralAIEmbeddings(
    model="mistral-embed",
    api_key=os.environ.get("MISTRAL_API_KEY", ""),
)

vector_store = Chroma(collection_name="job_descriptions",
                      embedding_function=embeddings,
                      persist_directory="./chroma_db")

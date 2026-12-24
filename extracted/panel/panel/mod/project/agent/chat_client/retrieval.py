import os
import sys
import requests
from typing import List, Dict, Any, Tuple
import openai

from .single_agent import SingleAgent

panelPath = os.getenv('BT_PANEL')
if not panelPath: panelPath = '/www/server/panel'
if panelPath not in sys.path:
    sys.path.insert(0, panelPath + "/class/")
try:
    import public
except ImportError:
    public = None


class RAGService:
    def __init__(
            self,
            session_dir: str,
            openai_api_key: str,
            openai_base_url: str,
            embedding_api_key: str = None,
            embedding_base_url: str = None,
            embedding_model_name: str = "text-embedding-v4",
            small_model_name: str = None,
            rag_retrieval_count: int = 10,
            rag_final_count: int = 5,
            default_headers: Dict = None
    ):
        self.session_dir = session_dir
        self.openai_api_key = openai_api_key
        self.openai_base_url = openai_base_url
        self.embedding_api_key = embedding_api_key or openai_api_key
        embedding_url = embedding_base_url or openai_base_url
        self.embedding_base_url = public.get_home_node(
            embedding_url) if embedding_url and 'bt.cn' in embedding_url else embedding_url
        self.embedding_model_name = embedding_model_name
        self.small_model_name = small_model_name
        self.rag_retrieval_count = rag_retrieval_count
        self.rag_final_count = rag_final_count

        # self.openai_client = openai.OpenAI(
        #     api_key=openai_api_key,
        #     base_url=openai_base_url,
        #     default_headers=default_headers
        # )

        self.emb_api_key = embedding_api_key
        self.emb_base_url = public.get_home_node(
            embedding_base_url) if embedding_base_url and 'bt.cn' in embedding_base_url else embedding_base_url
        self.emb_model_name = embedding_model_name

        self.embedding_client = openai.OpenAI(
            api_key=self.emb_api_key,
            base_url=self.emb_base_url,
            default_headers=default_headers
        )
        # else:
        #     self.embedding_client = self.openai_client

        self.small_model_name = small_model_name

    def close(self):
        self.embedding_client.close()

    def get_embedding(self, text: str) -> List[float]:
        try:
            model = self.emb_model_name or "text-embedding-3-small"
            text = text.replace("\n", " ")

            response = self.embedding_client.embeddings.create(
                input=[text],
                model=model
            )
            return response.data[0].embedding
        except Exception as e:
            return []

    def generate_context_prefix(self, user_text: str, ai_text: str) -> str:
        # 暂时禁用小模型精简功能
        return "[Context: General]"
        # try:
        #     prompt = (
        #         f"请分析以下对话片段，并提供一个非常简要的背景标签 (例如:[Context: Nginx Config]).\\n"
        #         f"Dialogue:\\nUser: {user_text}\\nAI: {ai_text}\\n\\nContext Label:"
        #     )
        #     model_name = self.small_model_name
        #     response = self.openai_client.chat.completions.create(
        #         model=model_name,
        #         messages=[{"role": "user", "content": prompt}],
        #         max_tokens=20
        #     )
        #     return response.choices[0].message.content.strip()
        # except Exception as e:
        #     return "[Context: General]"

    def search(self, query: str, session_id: str = None, score: float = 0.2, scope: str = "session",
               exclude_ids: List[str] = None, full_text: bool = True, session_history: List[Dict[str, Any]] = None,
               enable_rag_judgment: bool = None, ) -> List[str]:
        """
        从知识库中检索与查询最相关的上下文信息。
        - query: 用户查询文本
        - session_id: 当前会话ID（仅在scope为"session"时使用
        - score: 最小相似度分数阈值（范围0-1，默认0.2）
        - scope: 检索范围，"session"（仅当前会话）或"global"（所有会话）
        - exclude_ids: 要排除的消息ID列表（例如，当前对话中的消息ID，避免检索到自己）
        - full_text: 是否返回完整文本（包含时间戳等元信息）还是仅返回原始文本
        """
        # 移除 numpy引用 实际使用的是 ExternalRAGService.search
        raise NotImplementedError


class ExternalRAGService:
    API_URL = "https://www.bt.cn/plugin_api/chat/api/knowledge-base/retrieve"

    def __init__(
            self,
            appid: str = "bt_app_002",
            index_id: str = "main",
            rag_final_count: int = 5,
            enable_rag_judgment: bool = False,
            api_key: str = "--",
            base_url: str = "https://www.bt.cn/plugin_api/chat/openai/v3",
            model_name: str = "fast",
            default_headers: Dict[str, str] = None
    ):
        self.appid = appid
        self.rag_final_count = rag_final_count
        self.index_id = index_id
        self.enable_rag_judgment = enable_rag_judgment

        self.judgment_api_key = api_key
        self.judgment_base_url = public.get_home_node(base_url) if base_url and 'bt.cn' in base_url else base_url
        self.judgment_model_name = model_name
        self.judgment_default_headers = default_headers or {}

        if public is not None:
            user_info = public.get_user_info()
            self.uid = str(user_info.get('uid', ''))
            self.access_key = user_info.get('access_key', '')
        else:
            self.uid = ''
            self.access_key = ''

    def close(self):
        pass

    def _should_use_rag(self, user_input: str, session_history: List[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        判断是否需要 RAG 检索（内部方法）
        - user_input: 当前用户输入
        - session_history: 最近对话历史（用于结合上下文判断）
        """
        prompt = """你是一个 RAG 检索判断助手。根据用户输入和对话上下文，判断是否需要从外部知识库中检索相关信息来回答。

判断标准：
- 如果问题涉及特定领域知识、技术文档、产品信息、常见问题等，应该检索
- 如果是简单的闲聊、情感交流或通用知识，不需要检索
- 如果上下文中有明确指向特定领域的问题，应该检索

请以 JSON 格式返回：
{
    "use_rag": true/false,
    "confidence": 0.0-1.0,
    "reason": "判断理由"
}"""

        single_agent = None
        try:
            single_agent = SingleAgent(
                api_key=self.judgment_api_key,
                base_url=self.judgment_base_url,
                model_name=self.judgment_model_name,
                default_headers=self.judgment_default_headers,
                temperature=0.1
            )

            if session_history:
                formatted_history = []
                for msg in session_history:
                    role = msg.get("role", "user")
                    if msg.get("ismeta") or role not in ("user", "assistant"):
                        continue
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        content = " ".join(
                            c.get("text", "") for c in content
                            if c.get("type") == "text" and not c.get("ismeta")
                        )
                    if content:
                        formatted_history.append({"role": role, "content": str(content)})
                formatted_history = formatted_history[-6:]
                # logging.info(f"RAG Judgment Session History:{formatted_history}")
                result = single_agent.chat(
                    prompt=prompt,
                    messages=formatted_history,
                    input_text=f"当前用户输入：{user_input}",
                    json_response=True,
                    temperature=0.1,
                    extra_body={"enable_thinking": False}
                )
            else:
                result = single_agent.chat(
                    prompt=prompt,
                    input_text=user_input,
                    json_response=True,
                    temperature=0.1,
                    extra_body={"enable_thinking": False}
                )

            if result["success"]:
                return {
                    "use_rag": result["data"].get("use_rag", False),
                    "confidence": result["data"].get("confidence", 0.0),
                    "reason": result["data"].get("reason", "")
                }
            else:
                return {
                    "use_rag": True,
                    "confidence": 0.0,
                    "reason": result.get("error", "判断失败，默认检索")
                }
        except Exception as e:
            return {
                "use_rag": True,
                "confidence": 0.0,
                "reason": f"判断异常: {str(e)}，默认检索"
            }
        finally:
            if single_agent is not None:
                try:
                    single_agent.close()
                except Exception:
                    pass

    def search(self, query: str, score: float = 0.2, scope: str = "session", full_text: bool = True,
               enable_rag_judgment: bool = None, session_history: List[Dict[str, Any]] = None) -> List[str]:
        """
        从外部知识库检索与查询最相关的上下文信息。
        - query: 用户查询文本
        - score: 最小相似度分数阈值（范围0-1，默认0.2）
        - enable_rag_judgment: 覆盖类级别的判断开关
        - session_history: 最近对话历史（用于 RAG 判断时结合上下文）
        """
        if enable_rag_judgment is None:
            enable_rag_judgment = self.enable_rag_judgment
        if enable_rag_judgment:
            rag_judgment = self._should_use_rag(query, session_history)
            # logging.info(f"RAG Judgment: {rag_judgment}")
            # logging.info(f"Session: {session_history}")
            if not rag_judgment.get("use_rag", True):
                return []
        try:
            headers = {
                "Content-Type": "application/json",
                "uid": self.uid,
                "access-key": self.access_key,
                "appid": self.appid
            }

            payload = {
                "query": query,
                "dense_similarity_top_k": 100,
                "enable_reranking": True,
                "rerank_min_score": 0.5,
                "index_id": self.index_id,
                "rerank_top_n": self.rag_final_count
            }

            api_url = public.get_home_node(self.API_URL) if 'bt.cn' in self.API_URL else self.API_URL
            response = requests.post(
                api_url,
                headers=headers,
                json=payload,
                timeout=30
            )

            # public.print_log(response.text)

            if response.status_code != 200:
                return []

            result = response.json()

            if not result.get("status") or "data" not in result:
                return []

            nodes = result["data"].get("Nodes", [])

            filtered_docs = []
            for node in nodes:
                node_score = node.get("Score", 0)
                if node_score >= score:
                    text = node.get("Text", "")
                    if text:
                        filtered_docs.append(text)

            return filtered_docs[:self.rag_final_count]

        except Exception as e:
            return []

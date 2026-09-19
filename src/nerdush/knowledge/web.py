"""Tavily retrieval: scoped, retained, untrusted search material, never live evidence."""

from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
import sqlite3
from contextlib import contextmanager
from urllib.parse import urlsplit

from nerdush.contracts.base import canonical_json, digest, strict_json
from nerdush.contracts.knowledge import KnowledgePassage, KnowledgeSearchResult


@dataclass(frozen=True)
class WebSearchPolicy:
    enabled: bool = False
    base_url: str = 'https://api.tavily.com'
    api_key_env: str = 'TAVILY_API_KEY'
    timeout_seconds: int = 10
    max_results: int = 5
    search_depth: str = 'basic'
    include_domains: tuple[str, ...] = ()
    exclude_domains: tuple[str, ...] = ()

    def __post_init__(self):
        url = urlsplit(self.base_url)
        if url.scheme != 'https' or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError('invalid_search_endpoint')
        if type(self.enabled) is not bool or not 1 <= self.max_results <= 20 or self.timeout_seconds <= 0 or self.search_depth not in {'basic','advanced'}:
            raise ValueError('invalid_search_policy')


class TavilySearch:
    def __init__(self, *, path, policy, http, api_key):
        self.path, self.policy, self.http = Path(path), policy, http
        self._key = api_key
        if not self.path.is_absolute() or not policy.enabled or not api_key:
            raise ValueError('web_search_not_configured')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS web_results (binding TEXT PRIMARY KEY, scope TEXT NOT NULL, raw TEXT NOT NULL, result TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS web_cache (key TEXT PRIMARY KEY, observed TEXT NOT NULL, raw TEXT NOT NULL)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path,timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def scope(request):
        return canonical_json([request.grant.scope.model_dump(mode='json'),request.grant.actor_id,request.grant.revision])

    async def __call__(self, request):
        if request.source_id != 'knowledge.web' or request.authority != 'documentation' or 'knowledge.web' not in request.grant.permission_ids:
            raise ValueError('web_search_scope_denied')
        binding, scope = request.fingerprint(), self.scope(request)
        with self.connect() as db:
            row = db.execute('SELECT scope,result FROM web_results WHERE binding=?',(binding,)).fetchone()
        if row:
            if row[0] != scope:
                raise ValueError('web_search_scope_changed')
            return KnowledgeSearchResult.model_validate_json(row[1])
        payload = {'query':request.query.query,'max_results':self.policy.max_results,'search_depth':self.policy.search_depth,
            'topic':'general','include_answer':False,'include_raw_content':False,'include_images':False,
            'include_domains':list(self.policy.include_domains),'exclude_domains':list(self.policy.exclude_domains)}
        cache_key = digest([scope,asdict(self.policy),payload])
        with self.connect() as db:
            cached = db.execute('SELECT observed,raw FROM web_cache WHERE key=?',(cache_key,)).fetchone()
        checked = datetime.fromisoformat(cached[0]) if cached else request.as_of
        cached = cached if cached and 0 <= (request.as_of-checked).total_seconds() < min(300,request.max_age_seconds) else None
        raw = strict_json(cached[1]) if cached else await self.http.post(self.policy.base_url.rstrip('/')+'/search',{'Authorization':'Bearer '+self._key},payload,
            min(self.policy.timeout_seconds,(request.deadline_at-request.as_of).total_seconds()))
        if not cached:
            checked = request.as_of
        if not isinstance(raw,dict) or not isinstance(raw.get('results'),list) or raw.get('query') not in (None,request.query.query):
            raise ValueError('web_search_response_invalid')
        index, passages = digest([binding,raw]), []
        for ordinal,item in enumerate(raw['results']):
            uri = urlsplit(item.get('url',''))
            if uri.scheme not in {'http','https'} or not uri.netloc or uri.username or uri.password or not isinstance(item.get('content'),str):
                raise ValueError('web_search_result_invalid')
            # Complete returned item, including content and provenance. No local title/content slice.
            text = canonical_json(item)
            passages.append(KnowledgePassage(source_id=request.source_id,document_id='web:'+digest([ordinal,item['url']]),
                revision=index,document_digest=digest(item),title=item.get('title') or item['url'],uri=item['url'],language='und',
                authority='unverified',ordinal=ordinal,start=0,end=len(text),text=text,
                updated_at=checked,checked_at=checked,retrieved_at=request.as_of,
                query_digest=request.query.fingerprint(),index_digest=index,search_policy_digest=digest(payload),
                score=item.get('score',0)))
        result = KnowledgeSearchResult(request_digest=binding,index_digest=index,status='completed',passages=tuple(passages))
        with self.connect() as db:
            db.execute('INSERT INTO web_cache VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET observed=excluded.observed,raw=excluded.raw',
                (cache_key,checked.isoformat(),canonical_json(raw)))
            db.execute('INSERT OR IGNORE INTO web_results VALUES (?,?,?,?)',(binding,scope,canonical_json(raw),result.canonical_json()))
            saved = db.execute('SELECT result FROM web_results WHERE binding=?',(binding,)).fetchone()[0]
            if saved != result.canonical_json():
                raise ValueError('web_search_replay_conflict')
        return result

    async def revalidate(self, request, result, now):
        with self.connect() as db:
            row = db.execute('SELECT scope,result FROM web_results WHERE binding=?',(request.fingerprint(),)).fetchone()
        if (not row or row != (self.scope(request),result.canonical_json()) or
                not request.as_of <= now < min(request.deadline_at,request.grant.expires_at) or
                (now-request.as_of).total_seconds() > request.max_age_seconds or 'knowledge.web' not in request.grant.permission_ids):
            raise ValueError('web_search_provenance_or_authority_changed')
        if any((now-p.checked_at).total_seconds()>min(300,request.max_age_seconds) for p in result.passages):
            raise ValueError('web_search_became_stale')

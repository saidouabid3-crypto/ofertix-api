import pytest
from fastapi import HTTPException

from core.auth import require_user, require_active_user


class _Doc:
    def __init__(self, collection, doc_id):
        self._collection = collection
        self.id = doc_id

    @property
    def exists(self):
        return self.id in self._collection.data

    def get(self):
        return self

    def to_dict(self):
        value = self._collection.data.get(self.id)
        return dict(value) if value is not None else None

    def delete(self):
        self._collection.data.pop(self.id, None)

    def update(self, value):
        self.set(value, merge=True)

    def set(self, value, merge=False):
        if merge:
            current = dict(self._collection.data.get(self.id) or {})
            current.update(value)
            self._collection.data[self.id] = current
        else:
            self._collection.data[self.id] = dict(value)


class _Query:
    def __init__(self, collection, docs=None):
        self.collection = collection
        self.docs = docs
        self.max_items = None
        self.order_field = None
        self.descending = False

    def where(self, field, operator, value):
        docs = []
        for doc_id, data in self.collection.data.items():
            field_value = data.get(field)
            if operator == 'array_contains' and value in (field_value or []):
                docs.append((doc_id, data))
            elif operator == '==' and field_value == value:
                docs.append((doc_id, data))
        return _Query(self.collection, docs)

    def order_by(self, field, direction=None):
        self.order_field = field
        self.descending = str(direction).upper().endswith('DESCENDING')
        return self

    def limit(self, value):
        self.max_items = value
        return self

    def stream(self):
        docs = list(self.docs if self.docs is not None else self.collection.data.items())
        if self.order_field:
            docs.sort(
                key=lambda item: str(item[1].get(self.order_field) or ''),
                reverse=self.descending,
            )
        if self.max_items is not None:
            docs = docs[:self.max_items]
        return [_Doc(self.collection, doc_id) for doc_id, _ in docs]


class _Collection(_Query):
    def __init__(self, data=None):
        self.data = data or {}
        super().__init__(self)

    def document(self, doc_id=None):
        doc_id = doc_id or f'auto-{len(self.data) + 1}'
        return _Doc(self, doc_id)


class _Db:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, _Collection())


import core.firebase as firebase_module

firebase_module.db = _Db()

from repositories.message_repository import MessageRepository
from routes import messages as message_routes
from schemas.message_schema import SendMessageRequest, StartMarketplaceConversationRequest
from services.message_service import MessageService


def _public_listing(seller_id='seller-1', status='approved'):
    return {
        'sellerId': seller_id,
        'sellerName': 'Seller',
        'title': 'Phone',
        'price': 250,
        'currencyCode': 'EUR',
        'city': 'Madrid',
        'coverImage': 'https://example.com/phone.jpg',
        'status': status,
        'isActive': status == 'approved',
        'visibleToUsers': status == 'approved',
    }


def _repo(monkeypatch, listing=None):
    fake_db = _Db()
    fake_db.collection('marketplace_items').data['listing-1'] = (
        listing or _public_listing()
    )
    fake_db.collection('users').data.update(
        {
            'buyer-1': {'displayName': 'Buyer'},
            'seller-1': {'displayName': 'Seller'},
            'stranger-1': {'displayName': 'Stranger'},
        }
    )
    monkeypatch.setattr('repositories.message_repository.db', fake_db)
    return MessageRepository(), fake_db


def test_inbox_requires_auth_dependency():
    route = next(
        route
        for route in message_routes.router.routes
        if route.path == '/messages/inbox'
    )
    dependencies = {
        dependency.call
        for dependency in route.dependant.dependencies
    }
    assert require_user in dependencies
    with pytest.raises(HTTPException) as exc:
        require_user(authorization=None)
    assert exc.value.status_code == 401


def test_marketplace_start_is_idempotent(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    user = {'uid': 'buyer-1', 'name': 'Buyer'}

    first = repo.start_marketplace_conversation('listing-1', '', user)
    second = repo.start_marketplace_conversation('listing-1', '', user)

    assert first['id'] == second['id']
    assert len(fake_db.collection('conversations').data) == 1
    assert len(fake_db.collection('chat_messages').data) == 0


def test_existing_conversation_does_not_duplicate_initial_message(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    user = {'uid': 'buyer-1', 'name': 'Buyer'}

    repo.start_marketplace_conversation('listing-1', 'Hello', user)
    repo.start_marketplace_conversation('listing-1', 'Hello', user)

    assert len(fake_db.collection('chat_messages').data) == 1


def test_owner_cannot_contact_self(monkeypatch):
    repo, _ = _repo(monkeypatch)
    with pytest.raises(PermissionError, match='contact yourself'):
        repo.start_marketplace_conversation(
            'listing-1',
            '',
            {'uid': 'seller-1', 'name': 'Seller'},
        )


def test_pending_listing_cannot_be_contacted(monkeypatch):
    repo, _ = _repo(monkeypatch, _public_listing(status='pending'))
    with pytest.raises(PermissionError, match='not available'):
        repo.start_marketplace_conversation(
            'listing-1',
            '',
            {'uid': 'buyer-1', 'name': 'Buyer'},
        )


def test_participant_can_read_and_non_participant_cannot(monkeypatch):
    repo, _ = _repo(monkeypatch)
    conversation = repo.start_marketplace_conversation(
        'listing-1',
        'Hello',
        {'uid': 'buyer-1', 'name': 'Buyer'},
    )

    result = repo.require_conversation(conversation['id'], {'uid': 'seller-1'})
    assert result['listing_id'] == 'listing-1'
    with pytest.raises(PermissionError):
        repo.require_conversation(conversation['id'], {'uid': 'stranger-1'})


def test_send_message_updates_last_message(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    service = MessageService()
    service_repo = repo
    monkeypatch.setattr(
        'services.message_service.message_repository',
        service_repo,
    )
    conversation = repo.start_marketplace_conversation(
        'listing-1',
        '',
        {'uid': 'buyer-1', 'name': 'Buyer'},
    )

    message = service.send_message(
        conversation['id'],
        SendMessageRequest(text='Still available?'),
        {'uid': 'buyer-1', 'name': 'Buyer'},
    )

    stored = fake_db.collection('conversations').data[conversation['id']]
    assert message['text'] == 'Still available?'
    assert stored['last_message'] == 'Still available?'
    assert stored['unread_counts']['seller-1'] == 1


def test_offer_uses_listing_currency(monkeypatch):
    repo, _ = _repo(monkeypatch)
    conversation = repo.start_marketplace_conversation(
        'listing-1',
        '',
        {'uid': 'buyer-1', 'name': 'Buyer'},
    )

    offer = repo.add_offer(
        conversation['id'],
        sender_id='buyer-1',
        sender_name='Buyer',
        amount=200,
        currency='USD',
    )

    assert offer['offer_currency'] == 'EUR'


def test_inbox_is_bounded_and_sorted(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    for index in range(8):
        conversations[f'conv-{index}'] = {
            'id': f'conv-{index}',
            'participants': ['buyer-1', f'seller-{index}'],
            'last_message_at': f'2026-01-{index + 1:02d}T00:00:00',
            'created_at': '2026-01-01T00:00:00',
            'updated_at': '2026-01-01T00:00:00',
        }

    inbox = repo.get_inbox({'uid': 'buyer-1'}, limit=3)

    assert [item['id'] for item in inbox] == ['conv-7', 'conv-6', 'conv-5']
    assert len(inbox) == 3


def test_marketplace_start_schema_allows_no_fake_initial_message():
    payload = StartMarketplaceConversationRequest(listing_id='listing-1')
    assert payload.initial_message == ''


def test_starting_same_conversation_twice_is_idempotent(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    user = {'uid': 'buyer-1', 'name': 'Buyer'}

    first = repo.start_marketplace_conversation('listing-1', '', user)
    second = repo.start_marketplace_conversation('listing-1', '', user)

    assert first['id'] == second['id']
    assert len(fake_db.collection('conversations').data) == 1


def test_inbox_excludes_self_conversations(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    conversations['conv-real'] = {
        'id': 'conv-real',
        'participants': ['buyer-1', 'seller-1'],
        'last_message_at': '2026-01-02T00:00:00',
    }
    conversations['conv-self'] = {
        'id': 'conv-self',
        'participants': ['buyer-1', 'buyer-1'],
        'last_message_at': '2026-01-03T00:00:00',
    }

    inbox = repo.get_inbox({'uid': 'buyer-1'}, limit=10)

    assert [item['id'] for item in inbox] == ['conv-real']


def test_inbox_deduplicates_repeated_conversation_ids(monkeypatch):
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    conversations['conv-dup'] = {
        'id': 'conv-dup',
        'participants': ['buyer-1', 'seller-1'],
        'last_message_at': '2026-01-02T00:00:00',
    }

    inbox = repo.get_inbox({'uid': 'buyer-1'}, limit=10)
    inbox_again = repo.get_inbox({'uid': 'buyer-1'}, limit=10)

    assert [item['id'] for item in inbox] == ['conv-dup']
    assert [item['id'] for item in inbox_again] == ['conv-dup']


# ---------------------------------------------------------------------------
# archive / delete-for-me
# ---------------------------------------------------------------------------

def test_inbox_excludes_deleted_conversations(monkeypatch):
    """get_inbox must hide conversations where the caller is in deletedFor."""
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    conversations['conv-visible'] = {
        'id': 'conv-visible',
        'participants': ['buyer-1', 'seller-1'],
        'last_message_at': '2026-01-02T00:00:00',
    }
    conversations['conv-deleted'] = {
        'id': 'conv-deleted',
        'participants': ['buyer-1', 'seller-1'],
        'last_message_at': '2026-01-03T00:00:00',
        'deletedFor': ['buyer-1'],  # buyer deleted, seller still sees it
    }

    buyer_inbox = repo.get_inbox({'uid': 'buyer-1'}, limit=10)
    seller_inbox = repo.get_inbox({'uid': 'seller-1'}, limit=10)

    buyer_ids = [c['id'] for c in buyer_inbox]
    seller_ids = [c['id'] for c in seller_inbox]
    assert 'conv-deleted' not in buyer_ids
    assert 'conv-visible' in buyer_ids
    assert 'conv-deleted' in seller_ids  # seller is unaffected


def test_inbox_hides_archived_conversations_only_for_that_participant(monkeypatch):
    """Archiving a conversation for one user must not hide it for the other."""
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    conversations['conv-arch'] = {
        'id': 'conv-arch',
        'participants': ['buyer-1', 'seller-1'],
        'last_message_at': '2026-01-02T00:00:00',
        'archivedFor': ['buyer-1'],  # buyer archived it
    }

    # archivedFor hides the row only for the caller who archived it.
    buyer_inbox = repo.get_inbox({'uid': 'buyer-1'}, limit=10)
    seller_inbox = repo.get_inbox({'uid': 'seller-1'}, limit=10)

    assert 'conv-arch' not in [c['id'] for c in buyer_inbox]
    assert 'conv-arch' in [c['id'] for c in seller_inbox]


def test_check_participant_raises_for_non_participant(monkeypatch):
    """_check_participant must raise PermissionError for strangers."""
    repo, fake_db = _repo(monkeypatch)
    conversations = fake_db.collection('conversations').data
    conversations['conv-ab'] = {
        'id': 'conv-ab',
        'participants': ['buyer-1', 'seller-1'],
    }

    with pytest.raises(PermissionError, match='Forbidden'):
        repo._check_participant('conv-ab', 'stranger-1')


def test_check_participant_raises_for_missing_conversation(monkeypatch):
    """_check_participant must raise LookupError when conversation does not exist."""
    repo, _ = _repo(monkeypatch)

    with pytest.raises(LookupError, match='not found'):
        repo._check_participant('no-such-conv', 'buyer-1')


def test_archive_route_requires_auth():
    archive_route = next(
        (r for r in message_routes.router.routes
         if '/archive' in (r.path or '')),
        None,
    )
    assert archive_route is not None, 'archive route missing'
    deps = {d.call for d in archive_route.dependant.dependencies}
    assert require_active_user in deps


def test_delete_for_me_route_requires_auth():
    delete_route = next(
        (r for r in message_routes.router.routes
         if '/delete-for-me' in (r.path or '')),
        None,
    )
    assert delete_route is not None, 'delete-for-me route missing'
    deps = {d.call for d in delete_route.dependant.dependencies}
    assert require_active_user in deps


def test_block_prevents_new_messages_both_ways_and_preserves_chat_history(monkeypatch):
    from services.block_service import create_block, delete_block
    import core.firebase

    repo, fake_db = _repo(monkeypatch)
    monkeypatch.setattr(core.firebase, 'db', fake_db)
    buyer, seller = {'uid': 'buyer-1'}, {'uid': 'seller-1'}
    conversation = repo.start_marketplace_conversation('listing-1', 'Before', buyer)
    cid = conversation['id']
    create_block(seller['uid'], buyer['uid'])

    with pytest.raises(PermissionError, match='conversation is unavailable'):
        repo.start_marketplace_conversation('listing-1', 'After', buyer)
    for member in [buyer, seller]:
        with pytest.raises(PermissionError, match='conversation is unavailable'):
            repo.add_message(cid, member['uid'], 'Member', 'After')
    assert [m['text'] for m in repo.list_messages(cid, buyer)] == ['Before']

    delete_block(seller['uid'], buyer['uid'])
    assert repo.add_message(cid, buyer['uid'], 'Buyer', 'Unblocked')['text'] == 'Unblocked'


def test_reel_messages_use_the_same_block_policy_as_direct_messages(monkeypatch):
    from types import SimpleNamespace
    from repositories import message_repository as messages_module
    from services import smart_reel_service as reels_module
    from services.block_service import create_block
    import core.firebase

    repo, fake_db = _repo(monkeypatch)
    monkeypatch.setattr(core.firebase, 'db', fake_db)
    monkeypatch.setattr(messages_module, 'message_repository', repo)
    monkeypatch.setattr(reels_module, 'db', fake_db)
    monkeypatch.setattr(reels_module.smart_reel_repository, 'get_by_id',
                        lambda _rid: {'creator_id': 'seller-1', 'status': 'approved'})
    service = reels_module.smart_reel_service
    payload = SimpleNamespace(text='Hello')
    buyer = {'uid': 'buyer-1', 'name': 'Buyer'}
    assert service.send_message('reel-1', payload, buyer)['creator_id'] == 'seller-1'
    create_block('seller-1', 'buyer-1')
    with pytest.raises(PermissionError, match='conversation is unavailable'):
        service.send_message('reel-1', payload, buyer)


def test_reel_report_carries_target_reporter_and_date_into_admin_queue(monkeypatch):
    from repositories import admin_repository as admin_module
    from repositories import smart_reel_repository as reels_module

    fake_db = _Db()
    monkeypatch.setattr(admin_module, 'db', fake_db)
    monkeypatch.setattr(reels_module, 'db', fake_db)
    reel = fake_db.collection('smart_reels').document('reel-9')
    reel.set({'title': 'Kitchen offer', 'reports': 0})
    repo = reels_module.SmartReelRepository()
    assert repo.report_once('reel-9', 'member-1')['reports'] == 1
    assert repo.report_once('reel-9', 'member-1')['already_reported'] is True

    report, = admin_module.AdminRepository().list_reports()['reports']
    assert report['reportType'] == 'reel_report'
    assert report['targetId'] == 'reel-9'
    assert report['targetTitle'] == 'Kitchen offer'
    assert report['reporterId'] == 'member-1'
    assert report['createdAt']


def test_legacy_reel_report_still_has_target_reporter_and_date(monkeypatch):
    from repositories import admin_repository as admin_module

    fake_db = _Db()
    monkeypatch.setattr(admin_module, 'db', fake_db)
    fake_db.collection('reel_reports').document('legacy-1').set({
        'reel_id': 'reel-4',
        'viewer_id': 'member-2',
        'created_at': '2026-12-10T12:00:00',
    })
    report, = admin_module.AdminRepository().list_reports()['reports']
    assert (report['targetId'], report['reporterId'], report['createdAt']) == (
        'reel-4', 'member-2', '2026-12-10T12:00:00',
    )


def test_community_rules_acceptance_is_current_and_account_scoped(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import account
    from services import contribution_policy as policy

    db = _Db()
    monkeypatch.setattr(policy.firebase, 'db', db)
    app = FastAPI()
    app.include_router(account.router)
    actor = {'uid': 'alice'}
    path = '/api/account/community-acceptance'
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        app.dependency_overrides[require_active_user] = lambda: actor
        assert client.get(path).json()['accepted'] is False
        assert client.post(path, json={'version': 'old'}).status_code == 409
        assert client.post(path, json={'version': policy.VERSION, 'uid': 'bob'}).status_code == 422
        accepted = client.post(path, json={'version': policy.VERSION}).json()
        assert accepted['accepted'] is True
        assert accepted['acceptedAt']
        assert client.post(path, json={'version': policy.VERSION}).json() == accepted
        assert client.get(path).json() == accepted
        actor['uid'] = 'bob'
        assert client.get(path).json()['accepted'] is False
        actor['uid'] = 'alice'
        monkeypatch.setattr(policy, 'VERSION', 'new')
        assert client.get(path).json()['accepted'] is False


def test_staged_marketplace_gate_requires_current_agreement_before_writing(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import account, marketplace
    from services import contribution_policy as policy

    monkeypatch.setenv('REQUIRE_COMMUNITY_ACCEPTANCE_ON_UPLOAD', 'true')
    monkeypatch.setattr(policy.firebase, 'db', _Db())
    app = FastAPI()
    app.include_router(account.router)
    app.include_router(marketplace.router)
    app.dependency_overrides[require_active_user] = lambda: {'uid': 'seller'}
    writes = []
    def create(payload, current_user):
        writes.append(current_user['uid'])
        return {'ok': True}
    monkeypatch.setattr(marketplace.service, 'create_item', create)
    with TestClient(app) as client:
        assert client.post('/marketplace/items', json={}).status_code == 428
        assert writes == []
        assert client.post('/api/account/community-acceptance', json={'version': policy.VERSION}).status_code == 200
        assert client.post('/marketplace/items', json={}).status_code == 200
        assert writes == ['seller']

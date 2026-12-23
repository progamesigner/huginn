from app.core.channels import conversation_lock_key


def test_a_chat_outside_topics_keeps_the_lock_older_versions_take() -> None:
    assert conversation_lock_key('support', '42') == 'huginn:conv:support:42:lock'


def test_each_topic_of_a_chat_has_a_lock_of_its_own() -> None:
    keys = [conversation_lock_key('support', '42', topic) for topic in ('', '7', '8')]

    assert keys[1] == 'huginn:conv:support:42:t:7:lock'
    assert len(set(keys)) == 3

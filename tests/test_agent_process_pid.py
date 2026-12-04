from app.services.agent_session_manager import _AgentProcess


class FakePopen:
    pid = 12345

    def poll(self):
        return None


def test_agent_process_exposes_worker_pid():
    process = _AgentProcess(FakePopen())
    assert process.pid == 12345

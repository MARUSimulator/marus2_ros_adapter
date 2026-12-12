import sys
import os
import pytest
from concurrent import futures
import grpc

try:
    import rclpy
    from geometry_msgs.msg import PoseWithCovarianceStamped
    from marus2_ros_adapter.grpc_utils import ros_handle as rh
    from marus2_ros_adapter.services.sensor_streaming import SensorStreaming
    from marus2_ros_adapter.services.sensor_callbacks import publish_depth
    import sensor_streaming_pb2_grpc
    from sensor_streaming_pb2 import DepthStreamingRequest
    import geometry_pb2 as geometry_proto
    import std_pb2
    from tests.node_test_helper import NodeTestHelper
    HAS_DEPS = True
except ImportError as e:
    HAS_DEPS = False

try:
    from marus2_ros_adapter import server as server_module
    HAS_SERVER_MODULE = True
except ImportError:
    server_module = None
    HAS_SERVER_MODULE = False

TEST_PORT = 30058


@pytest.fixture(scope="module")
def ros_node():
    if not HAS_DEPS:
        pytest.skip("Dependencies not installed")
    rh.init("test_grpc_server_node")
    helper = NodeTestHelper("test_listener_node")
    yield helper
    helper.dispose()
    rh.shutdown()


@pytest.fixture(scope="module")
def grpc_server():
    if not HAS_DEPS:
        pytest.skip("Dependencies not installed")
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=5))
    callbacks = {
        "StreamDepthSensor": [publish_depth]
    }
    servicer = SensorStreaming(callbacks)
    sensor_streaming_pb2_grpc.add_SensorStreamingServicer_to_server(servicer, server)
    server.add_insecure_port(f"127.0.0.1:{TEST_PORT}")
    server.start()
    yield server
    server.stop(grace=0.5)


@pytest.fixture(scope="module")
def streaming_client(grpc_server):
    channel = grpc.insecure_channel(f"127.0.0.1:{TEST_PORT}")
    client = sensor_streaming_pb2_grpc.SensorStreamingStub(channel)
    yield client
    channel.close()


class TestServer:

    def test_depth_streaming(self, streaming_client, ros_node):
        sub_name = "/depth_test"
        ros_node.subscribe(sub_name, PoseWithCovarianceStamped)

        pose = geometry_proto.PoseWithCovarianceStamped(
            pose=geometry_proto.PoseWithCovariance(
                pose=geometry_proto.Pose(
                    position=geometry_proto.Point(x=1.0, z=-2.0)
                )
            )
        )
        request = DepthStreamingRequest(data=pose, address=sub_name)

        response = streaming_client.StreamDepthSensor(iter([request]))
        assert response is not None

        has_data = ros_node.wait_for_response(sub_name, timeout=3.0)
        assert has_data is True, "Subscriber did not receive depth message within timeout"

        data = ros_node.get_subscriber_data(sub_name)
        assert data is not None
        assert data.pose.pose.position.z == 2.0, "z should be inverted to 2.0"
        assert data.pose.pose.position.x == 0.0, "x should be 0.0"


@pytest.mark.skipif(not HAS_SERVER_MODULE, reason="server module dependencies not installed")
class TestGrpcVersionCheck:

    @pytest.mark.parametrize("version", ["1.30.2", "1.43.9", "0.99.0"])
    def test_rejects_unsupported_version(self, monkeypatch, version):
        errors = []
        monkeypatch.setattr(server_module.grpc, "__version__", version, raising=False)
        monkeypatch.setattr(server_module.rh, "logerr", errors.append)

        with pytest.raises(RuntimeError) as exc_info:
            server_module._check_grpc_version()

        msg = str(exc_info.value)
        assert version in msg
        assert "1.44.0" in msg
        assert len(errors) == 1

    @pytest.mark.parametrize("version", ["1.44.0", "1.51.1", "1.86.0", "2.0.0"])
    def test_accepts_supported_versions(self, monkeypatch, version):
        errors = []
        warnings = []
        monkeypatch.setattr(server_module.grpc, "__version__", version, raising=False)
        monkeypatch.setattr(server_module.rh, "logerr", errors.append)
        monkeypatch.setattr(server_module.rh, "logwarn", warnings.append)

        server_module._check_grpc_version()

        assert errors == []
        assert warnings == []

    @pytest.mark.parametrize("version", [None, ""])
    def test_warns_when_version_missing(self, monkeypatch, version):
        warnings = []
        monkeypatch.setattr(server_module.grpc, "__version__", version, raising=False)
        monkeypatch.setattr(server_module.rh, "logwarn", warnings.append)

        server_module._check_grpc_version()

        assert len(warnings) == 1

    @pytest.mark.parametrize("version", ["unknown", "1", "1.44rc1"])
    def test_warns_when_version_unparseable(self, monkeypatch, version):
        warnings = []
        monkeypatch.setattr(server_module.grpc, "__version__", version, raising=False)
        monkeypatch.setattr(server_module.rh, "logwarn", warnings.append)

        server_module._check_grpc_version()

        assert len(warnings) == 1


@pytest.mark.skipif(not HAS_SERVER_MODULE, reason="server module dependencies not installed")
class TestServerStartupGuards:

    def test_main_checks_grpc_version_before_ros_init(self, monkeypatch):
        init_calls = []
        monkeypatch.setattr(server_module.grpc, "__version__", "1.30.2", raising=False)
        monkeypatch.setattr(server_module.rh, "init", lambda *args, **kwargs: init_calls.append(args))

        with pytest.raises(RuntimeError):
            server_module.main()

        assert init_calls == []

    def test_serve_raises_and_shuts_down_on_bind_failure(self, monkeypatch):
        errors = []
        shutdown_calls = []

        class DummyServer:
            def add_generic_rpc_handlers(self, *args, **kwargs):
                pass

            def add_registered_method_handlers(self, *args, **kwargs):
                pass

            def add_insecure_port(self, addr):
                return 0

            def start(self):
                raise AssertionError("server.start should not be called")

            def stop(self, grace=None):
                pass

        monkeypatch.setattr(server_module.grpc, "server", lambda *args, **kwargs: DummyServer())
        monkeypatch.setattr(server_module.rh, "logerr", errors.append)
        monkeypatch.setattr(server_module.rh, "shutdown", lambda: shutdown_calls.append(True))

        with pytest.raises(RuntimeError) as exc_info:
            server_module.serve("127.0.0.1", 30052)

        assert "Failed to bind gRPC server to 127.0.0.1:30052" in str(exc_info.value)
        assert len(errors) == 1
        assert shutdown_calls == [True]

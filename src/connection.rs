//! Bind each capability selection to a single HTTP/2 transport.
use hyper_util::{client::legacy::connect::HttpConnector, rt::TokioIo};
use std::{
    io,
    net::SocketAddr,
    pin::Pin,
    task::{Context, Poll},
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    sync::watch,
};
use tonic::transport::{Channel, Endpoint, Uri};
use tower::ServiceExt;

pub struct Connection {
    pub channel: Channel,
    pub closed: watch::Receiver<()>,
}
impl Connection {
    pub fn open(endpoint: &Endpoint) -> Self {
        let mut tcp = HttpConnector::new();
        tcp.enforce_http(false);
        tcp.set_nodelay(true);
        let (tx, closed) = watch::channel(());
        // Do not let tonic transparently send Invoke on a fresh connection.
        // A replacement channel always starts with Discover.
        let mut first = Some((tcp, tx));
        let connector = tower::service_fn(move |uri: Uri| {
            let next = first.take();
            async move {
                let (tcp, guard) =
                    next.ok_or_else(|| io::Error::from(io::ErrorKind::NotConnected))?;
                let socket = if uri.scheme_str() == Some("http") {
                    let port = uri.port_u16().unwrap_or(80);
                    let targets: Vec<_> =
                        crate::config::loopback_ips(uri.host().unwrap_or_default())
                            .iter()
                            .map(|ip| SocketAddr::new(*ip, port))
                            .collect();
                    let socket = TcpStream::connect(targets.as_slice()).await?;
                    socket.set_nodelay(true)?;
                    socket
                } else {
                    tcp.oneshot(uri)
                        .await
                        .map_err(io::Error::other)?
                        .into_inner()
                };
                Ok::<_, io::Error>(TokioIo::new(TrackedSocket {
                    socket,
                    _guard: guard,
                }))
            }
        });
        Self {
            channel: endpoint.connect_with_connector_lazy(connector),
            closed,
        }
    }
}

// Dropping the transport wakes the negotiation task even on idle connections.
struct TrackedSocket {
    socket: TcpStream,
    _guard: watch::Sender<()>,
}
impl AsyncRead for TrackedSocket {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_read(cx, buf)
    }
}
impl AsyncWrite for TrackedSocket {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.socket).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.socket).poll_shutdown(cx)
    }
}

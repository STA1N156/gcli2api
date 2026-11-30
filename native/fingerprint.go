package main

import (
	"context"
	"crypto/tls"
	"fmt"
	"net"
	"net/http"
	"net/url"

	"gcli2api/agy-http/httpwire"
	"gcli2api/agy-http/proxyutil"
	utls "github.com/refraction-networking/utls"
	"golang.org/x/net/proxy"
)

func CloneAntigravityTransport(base *http.Transport) *http.Transport {
	if base == nil {
		base, _ = http.DefaultTransport.(*http.Transport)
	}
	if base == nil {
		base = &http.Transport{}
	}
	transport := base.Clone()
	transport.ForceAttemptHTTP2 = false
	transport.TLSNextProto = make(map[string]func(string, *tls.Conn) http.RoundTripper)
	if transport.TLSClientConfig == nil {
		transport.TLSClientConfig = &tls.Config{}
	} else {
		transport.TLSClientConfig = transport.TLSClientConfig.Clone()
	}
	transport.TLSClientConfig.NextProtos = []string{"http/1.1"}
	// Keep explicitly supplied TLS dialers, including already configured clones.
	if base.DialTLSContext != nil {
		return transport
	}
	dialContext, proxyForRequest := transport.DialContext, transport.Proxy
	// Tunnel proxies before TLS so the upstream always sees the same profile.
	transport.Proxy = nil
	dial := func(ctx context.Context, network, address, scheme string) (net.Conn, error) {
		if proxyForRequest != nil {
			proxyURL, err := proxyForRequest((&http.Request{URL: &url.URL{Scheme: scheme, Host: address}}).WithContext(ctx))
			if err != nil {
				return nil, err
			}
			if proxyURL != nil {
				dialer, _, err := proxyutil.BuildDialer(proxyURL.String())
				if err != nil {
					return nil, err
				}
				if contextual, ok := dialer.(proxy.ContextDialer); ok {
					return contextual.DialContext(ctx, network, address)
				}
				return nil, fmt.Errorf("antigravity: proxy dialer does not support context")
			}
		}
		if dialContext != nil {
			return dialContext(ctx, network, address)
		}
		return (&net.Dialer{}).DialContext(ctx, network, address)
	}
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		conn, err := dial(ctx, network, address, "http")
		if err != nil {
			return nil, err
		}
		return httpwire.NewOrderedRequestConn(conn, antigravityHeaderOrder), nil
	}
	transport.DialTLSContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		conn, err := dial(ctx, network, address, "https")
		if err != nil {
			return nil, err
		}
		host, _, err := net.SplitHostPort(address)
		if err != nil {
			_ = conn.Close()
			return nil, err
		}
		baseConfig := transport.TLSClientConfig
		if baseConfig.ServerName != "" {
			host = baseConfig.ServerName
		}
		config := &utls.Config{ServerName: host, RootCAs: baseConfig.RootCAs, InsecureSkipVerify: baseConfig.InsecureSkipVerify, VerifyPeerCertificate: baseConfig.VerifyPeerCertificate}
		if verify := baseConfig.VerifyConnection; verify != nil {
			config.VerifyConnection = func(state utls.ConnectionState) error {
				return verify(tls.ConnectionState{Version: state.Version, HandshakeComplete: state.HandshakeComplete, DidResume: state.DidResume, CipherSuite: state.CipherSuite, NegotiatedProtocol: state.NegotiatedProtocol, ServerName: state.ServerName, PeerCertificates: state.PeerCertificates, VerifiedChains: state.VerifiedChains})
			}
		}
		secured := utls.UClient(conn, config, utls.HelloCustom)
		if err = secured.ApplyPreset(antigravityHubHello()); err == nil {
			err = secured.HandshakeContext(ctx)
		}
		if err != nil {
			_ = conn.Close()
			return nil, fmt.Errorf("antigravity TLS: %w", err)
		}
		return httpwire.NewOrderedRequestConn(secured, antigravityHeaderOrder), nil
	}
	return transport
}

var antigravityHeaders = []string{"Host", "User-Agent", "Content-Length", "Transfer-Encoding", "Authorization", "Content-Type", "Accept-Encoding"}

func antigravityHeaderOrder(_, _ string) []string {
	return antigravityHeaders
}

// Match the official Hub 2.36.0 Windows ClientHello captured on 2026-11-30.
func antigravityHubHello() *utls.ClientHelloSpec {
	signatures := []utls.SignatureScheme{2308, 2309, 2310, 2052, 1027, 2055, 2053, 2054, 1025, 1281, 1537, 1283, 1539}
	return &utls.ClientHelloSpec{
		TLSVersMin: utls.VersionTLS12, TLSVersMax: utls.VersionTLS13,
		CipherSuites:       []uint16{49195, 49199, 49196, 49200, 52393, 52392, 49161, 49171, 49162, 49172, 4865, 4866, 4867},
		CompressionMethods: []byte{0},
		Extensions: []utls.TLSExtension{
			&utls.SNIExtension{},
			&utls.SupportedPointsExtension{SupportedPoints: []byte{0}},
			&utls.RenegotiationInfoExtension{Renegotiation: utls.RenegotiateOnceAsClient},
			&utls.ExtendedMasterSecretExtension{},
			&utls.SCTExtension{},
			&utls.StatusRequestExtension{},
			&utls.SupportedCurvesExtension{Curves: []utls.CurveID{utls.X25519MLKEM768, 4587, 4589, 29, 23, 24, 25}},
			&utls.SignatureAlgorithmsExtension{SupportedSignatureAlgorithms: signatures},
			&utls.SignatureAlgorithmsCertExtension{SupportedSignatureAlgorithms: append(signatures, 513, 515)},
			&utls.ALPNExtension{AlpnProtocols: []string{"http/1.1"}},
			&utls.SupportedVersionsExtension{Versions: []uint16{utls.VersionTLS13, utls.VersionTLS12}},
			&utls.KeyShareExtension{KeyShares: []utls.KeyShare{{Group: utls.X25519MLKEM768}, {Group: utls.X25519}}},
		},
	}
}

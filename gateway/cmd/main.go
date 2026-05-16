// AutoFix AI v5.0 — Go API Gateway
// Fasthttp + gRPC-gateway pattern (via HTTP reverse proxy + SSE fan-out)
// JWT RS256 verification via golang-jwt + JWKS cache
// Rate limiting: token bucket per user via Redis Lua
// SSE fan-out: single broker goroutine, bounded per-sub channels
package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/MicahParks/keyfunc/v3"
	"github.com/golang-jwt/jwt/v5"
	"github.com/redis/go-redis/v9"
	"github.com/valyala/fasthttp"
	"github.com/valyala/fasthttp/fasthttpadaptor"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

// ── Config ────────────────────────────────────────────────────────────────────
type Config struct {
	Port       string
	BackendURL string
	RedisURL   string
	JWKSUrl    string
	JWTIssuer  string
	LogLevel   string
}

func configFromEnv() Config {
	getenv := func(key, fallback string) string {
		if v := os.Getenv(key); v != "" {
			return v
		}
		return fallback
	}
	return Config{
		Port:       getenv("PORT", "80"),
		BackendURL: getenv("BACKEND_URL", "http://api:8000"),
		RedisURL:   getenv("REDIS_URL", "redis://redis:6379/0"),
		JWKSUrl:    getenv("JWKS_URL", "http://api:8000/.well-known/jwks.json"),
		JWTIssuer:  getenv("JWT_ISSUER", "https://autofix.ai"),
	}
}

// ── Metrics ───────────────────────────────────────────────────────────────────
var (
	reqTotal = prometheus.NewCounterVec(prometheus.CounterOpts{
		Name: "gateway_requests_total", Help: "Total requests",
	}, []string{"method", "path", "status"})
	reqDuration = prometheus.NewHistogramVec(prometheus.HistogramOpts{
		Name:    "gateway_request_duration_seconds",
		Buckets: []float64{.001, .005, .01, .025, .05, .1, .25, .5, 1, 2.5},
	}, []string{"method", "path"})
	sseConns = prometheus.NewGauge(prometheus.GaugeOpts{
		Name: "gateway_sse_connections_active", Help: "Active SSE connections",
	})
	jwtVerifyDuration = prometheus.NewHistogram(prometheus.HistogramOpts{
		Name:    "gateway_jwt_verify_seconds",
		Buckets: []float64{.0001, .0005, .001, .005, .01},
	})
)

func init() {
	prometheus.MustRegister(reqTotal, reqDuration, sseConns, jwtVerifyDuration)
}

// ── JWT Verifier ──────────────────────────────────────────────────────────────
type JWTVerifier struct {
	jwks      *keyfunc.JWKS
	issuer    string
}

func NewJWTVerifier(jwksURL, issuer string) (*JWTVerifier, error) {
	jwks, err := keyfunc.NewDefaultCtx(context.Background(), []string{jwksURL})
	if err != nil {
		return nil, fmt.Errorf("keyfunc.NewDefault: %w", err)
	}
	return &JWTVerifier{jwks: jwks, issuer: issuer}, nil
}

type Claims struct {
	UserID string   `json:"sub"`
	Org    string   `json:"org"`
	Role   string   `json:"role"`
	Scopes []string `json:"scopes"`
	jwt.RegisteredClaims
}

func (v *JWTVerifier) Verify(tokenStr string) (*Claims, error) {
	t := time.Now()
	defer func() { jwtVerifyDuration.Observe(time.Since(t).Seconds()) }()

	parsed, err := jwt.ParseWithClaims(tokenStr, &Claims{}, v.jwks.Keyfunc,
		jwt.WithValidMethods([]string{"RS256"}), // CRITICAL: prevent alg=none attack
		jwt.WithIssuer(v.issuer),
		jwt.WithAudience("autofix-api"),
		jwt.WithExpirationRequired(),
		jwt.WithLeeway(30*time.Second),
	)
	if err != nil {
		return nil, err
	}
	claims, ok := parsed.Claims.(*Claims)
	if !ok || !parsed.Valid {
		return nil, fmt.Errorf("invalid claims")
	}
	return claims, nil
}

// ── Rate Limiter (Redis token bucket) ─────────────────────────────────────────
const rateLimitLua = `
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local cur = redis.call('INCR', key)
if cur == 1 then redis.call('EXPIRE', key, window) end
if cur > limit then return 0 end
return 1
`

type RateLimiter struct {
	rdb    *redis.Client
	script *redis.Script
}

func NewRateLimiter(rdbURL string) (*RateLimiter, error) {
	opt, err := redis.ParseURL(rdbURL)
	if err != nil {
		return nil, err
	}
	rdb := redis.NewClient(opt)
	if err := rdb.Ping(context.Background()).Err(); err != nil {
		return nil, fmt.Errorf("redis ping: %w", err)
	}
	return &RateLimiter{rdb: rdb, script: redis.NewScript(rateLimitLua)}, nil
}

func (r *RateLimiter) Allow(ctx context.Context, key string, limit int, windowSecs int) (bool, error) {
	result, err := r.script.Run(ctx, r.rdb,
		[]string{"ratelimit:" + key},
		limit, windowSecs,
	).Int()
	return result == 1, err
}

// ── SSE Hub (broker goroutine pattern) ────────────────────────────────────────
type SSEEvent struct {
	Type string
	Data string
}

type SSESubscriber struct {
	id  uint64
	ch  chan SSEEvent
	ctx context.Context
}

type SSEHub struct {
	subs    sync.Map
	nextID  atomic.Uint64
	bcast   chan SSEEvent
}

func NewSSEHub() *SSEHub {
	h := &SSEHub{bcast: make(chan SSEEvent, 256)}
	go h.run()
	return h
}

func (h *SSEHub) run() {
	for ev := range h.bcast {
		h.subs.Range(func(_, v any) bool {
			sub := v.(*SSESubscriber)
			select {
			case sub.ch <- ev:
			default: // drop if subscriber is slow
			}
			return true
		})
	}
}

func (h *SSEHub) Add(ctx context.Context) *SSESubscriber {
	sub := &SSESubscriber{
		id:  h.nextID.Add(1),
		ch:  make(chan SSEEvent, 16),
		ctx: ctx,
	}
	h.subs.Store(sub.id, sub)
	sseConns.Inc()
	return sub
}

func (h *SSEHub) Remove(id uint64) {
	h.subs.Delete(id)
	sseConns.Dec()
}

// ── Gateway ───────────────────────────────────────────────────────────────────
type Gateway struct {
	cfg         Config
	jwt         *JWTVerifier
	rate        *RateLimiter
	hub         *SSEHub
}

func NewGateway(cfg Config) (*Gateway, error) {
	jwtV, err := NewJWTVerifier(cfg.JWKSUrl, cfg.JWTIssuer)
	if err != nil {
		log.Printf("WARN: JWT verifier init failed: %v (continuing in dev mode)", err)
	}
	rl, err := NewRateLimiter(cfg.RedisURL)
	if err != nil {
		log.Printf("WARN: Redis unavailable: %v", err)
		rl = nil
	}
	return &Gateway{
		cfg:  cfg,
		jwt:  jwtV,
		rate: rl,
		hub:  NewSSEHub(),
	}, nil
}

func (g *Gateway) Handler(ctx *fasthttp.RequestCtx) {
	start := time.Now()
	path := string(ctx.Path())
	method := string(ctx.Method())

	defer func() {
		reqTotal.WithLabelValues(method, path, fmt.Sprintf("%d", ctx.Response.StatusCode())).Inc()
		reqDuration.WithLabelValues(method, path).Observe(time.Since(start).Seconds())
	}()

	// Health check — no auth
	if string(ctx.Path()) == "/health" {
		ctx.SetStatusCode(200)
		ctx.SetBodyString(`{"status":"ok","service":"gateway"}`)
		return
	}

	// Auth check (skip for public endpoints)
	if !g.isPublic(path) {
		claims, err := g.authenticate(ctx)
		if err != nil {
			ctx.SetStatusCode(401)
			ctx.SetBodyString(`{"detail":"Unauthorized"}`)
			return
		}

		// Rate limiting
		if g.rate != nil && method == "POST" && strings.HasPrefix(path, "/api/v1/repairs") {
			allowed, _ := g.rate.Allow(ctx, claims.UserID, 10, 60)
			if !allowed {
				ctx.SetStatusCode(429)
				ctx.SetBodyString(`{"detail":"Rate limit exceeded"}`)
				return
			}
		}
	}

	// SSE path — special handling
	if method == "POST" && strings.HasPrefix(path, "/api/v1/repairs") {
		g.proxySSE(ctx)
		return
	}

	// Standard reverse proxy
	g.proxyHTTP(ctx)
}

func (g *Gateway) authenticate(ctx *fasthttp.RequestCtx) (*Claims, error) {
	// Try Bearer token
	auth := string(ctx.Request.Header.Peek("Authorization"))
	if strings.HasPrefix(auth, "Bearer ") && g.jwt != nil {
		return g.jwt.Verify(strings.TrimPrefix(auth, "Bearer "))
	}
	// API key passthrough — validated by backend
	if string(ctx.Request.Header.Peek("X-API-Key")) != "" {
		return &Claims{}, nil
	}
	return nil, fmt.Errorf("no credentials")
}

func (g *Gateway) isPublic(path string) bool {
	public := []string{"/health", "/.well-known/", "/api/v1/auth/login", "/api/v1/auth/register", "/metrics"}
	for _, p := range public {
		if strings.HasPrefix(path, p) {
			return true
		}
	}
	return false
}

func (g *Gateway) proxySSE(ctx *fasthttp.RequestCtx) {
	// Proxy to backend, fan-out SSE
	backendURL := g.cfg.BackendURL + string(ctx.RequestURI())

	// Forward request body to backend
	req, err := http.NewRequest("POST", backendURL, strings.NewReader(string(ctx.PostBody())))
	if err != nil {
		ctx.SetStatusCode(500)
		return
	}
	req.Header.Set("Content-Type", "application/json")
	// Forward auth headers
	ctx.Request.Header.VisitAll(func(k, v []byte) {
		req.Header.Set(string(k), string(v))
	})

	client := &http.Client{Timeout: 180 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		ctx.SetStatusCode(502)
		return
	}
	defer resp.Body.Close()

	// Set SSE response headers
	ctx.Response.Header.Set("Content-Type", "text/event-stream")
	ctx.Response.Header.Set("Cache-Control", "no-cache")
	ctx.Response.Header.Set("X-Accel-Buffering", "no")
	ctx.Response.Header.Set("Connection", "keep-alive")
	ctx.SetStatusCode(200)

	sub := g.hub.Add(ctx)
	defer g.hub.Remove(sub.id)

	// Stream from backend to client
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()

	scanner := bufio.NewScanner(resp.Body)
	for scanner.Scan() {
		line := scanner.Text()
		if line != "" {
			ctx.Response.BodyWriter().Write([]byte(line + "\n"))
		} else {
			ctx.Response.BodyWriter().Write([]byte("\n"))
		}
		if f, ok := ctx.Response.BodyWriter().(http.Flusher); ok {
			f.Flush()
		}
		// Check if done
		if strings.Contains(line, `"done":true`) {
			return
		}
	}
}

func (g *Gateway) proxyHTTP(ctx *fasthttp.RequestCtx) {
	backendURL := g.cfg.BackendURL + string(ctx.RequestURI())
	req, err := http.NewRequest(string(ctx.Method()), backendURL,
		strings.NewReader(string(ctx.PostBody())))
	if err != nil {
		ctx.SetStatusCode(500)
		return
	}
	// Forward all headers
	ctx.Request.Header.VisitAll(func(k, v []byte) {
		req.Header.Set(string(k), string(v))
	})

	client := &http.Client{Timeout: 30 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		ctx.SetStatusCode(502)
		ctx.SetBodyString(`{"detail":"Backend unavailable"}`)
		return
	}
	defer resp.Body.Close()

	ctx.SetStatusCode(resp.StatusCode)
	for k := range resp.Header {
		ctx.Response.Header.Set(k, resp.Header.Get(k))
	}
	body, _ := io.ReadAll(resp.Body)
	ctx.SetBody(body)
}

// ── Main ──────────────────────────────────────────────────────────────────────
func main() {
	cfg := configFromEnv()
	log.Printf("AutoFix Gateway starting on :%s → %s", cfg.Port, cfg.BackendURL)

	gw, err := NewGateway(cfg)
	if err != nil {
		log.Fatalf("Gateway init: %v", err)
	}

	// Prometheus metrics on separate port
	go func() {
		mux := http.NewServeMux()
		mux.Handle("/metrics", promhttp.Handler())
		log.Printf("Metrics on :9091")
		http.ListenAndServe(":9091", mux)
	}()

	server := &fasthttp.Server{
		Handler:            gw.Handler,
		ReadTimeout:        180 * time.Second,
		WriteTimeout:       180 * time.Second,
		MaxRequestBodySize: 4 * 1024 * 1024, // 4MB
		Name:               "autofix-gateway/5.0",
	}

	log.Fatal(server.ListenAndServe(":" + cfg.Port))
}

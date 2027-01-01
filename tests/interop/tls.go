package main

import (
	"context"
	"fmt"
	"log"
	"net"
	"os"
	"sync"
	"time"

	pb "example.org/interop/maxloreserver/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/peer"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

type platform struct {
	receiver
	mu       sync.Mutex
	stored   map[string]*pb.InvokeRequest
	attempts map[string]int
}

func check(ctx context.Context) error {
	auth := metadata.ValueFromIncomingContext(ctx, "authorization")
	if len(auth) != 1 || auth[0] != "Bearer shared-private" {
		return status.Error(codes.Unauthenticated, "invalid")
	}
	deadline, ok := ctx.Deadline()
	if !ok || time.Until(deadline) < 4*time.Second || time.Until(deadline) > 5100*time.Millisecond {
		return status.Error(codes.InvalidArgument, "deadline")
	}
	return nil
}

func (p *platform) Discover(ctx context.Context, r *pb.DiscoverRequest) (*pb.DiscoverResponse, error) {
	if err := check(ctx); err != nil {
		return nil, err
	}
	if len(r.Capabilities) != 11 {
		return nil, status.Error(codes.InvalidArgument, "capabilities")
	}
	info, _ := peer.FromContext(ctx)
	fmt.Println("ready", info.Addr)
	if _, err := os.Stat("policy"); err == nil {
		selection, _ := os.ReadFile("selection")
		subset := []*pb.Capability{}
		for _, c := range r.Capabilities {
			if c.HookPoint == pb.HookPoint_HOOK_POINT_BRANCH_PUSH && (len(selection) == 0 || string(selection) == c.Phase.String()) {
				subset = append(subset, c)
			}
		}
		return &pb.DiscoverResponse{SelectedVersion: 1, Capabilities: subset}, nil
	}
	return p.receiver.Discover(ctx, r)
}

func (p *platform) save(r *pb.InvokeRequest) (int, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	id := r.GetEventId()
	if prev, ok := p.stored[id]; ok && !proto.Equal(prev, r) {
		return 0, status.Error(codes.AlreadyExists, "conflict")
	}
	p.stored[id] = r
	p.attempts[id]++
	return p.attempts[id], nil
}

func (p *platform) Invoke(ctx context.Context, r *pb.InvokeRequest) (*pb.InvokeResponse, error) {
	if err := check(ctx); err != nil {
		return nil, err
	}
	info, _ := peer.FromContext(ctx)
	fmt.Println("invoke", info.Addr, protojson.Format(r))
	switch r.Phase {
	case pb.Phase_PHASE_PRE:
		if r.GetCorrelationId() == "secure" {
			time.Sleep(1150 * time.Millisecond)
		}
		policy, _ := os.ReadFile("policy")
		if string(policy) == "cancelled" {
			return nil, status.Error(codes.Canceled, "Timeout expired")
		}
		if string(policy) == "precondition" || r.GetActor() == "unmapped" {
			return nil, status.Error(codes.FailedPrecondition, "not mapped")
		}
		if string(policy) == "timeout" {
			<-ctx.Done()
			return nil, ctx.Err()
		}
		if string(policy) == "deny" || r.GetActor() == "blocked" {
			return &pb.InvokeResponse{Result: &pb.InvokeResponse_Pre{Pre: &pb.PreResult{Decision: pb.Decision_DECISION_DENY}}}, nil
		}
	case pb.Phase_PHASE_POST:
		n, err := p.save(r)
		if err != nil {
			return nil, err
		}
		if n == 1 {
			return nil, status.Error(codes.DeadlineExceeded, "ack lost")
		}
		if n == 2 {
			return &pb.InvokeResponse{Result: &pb.InvokeResponse_Post{Post: &pb.PostResult{EventId: "wrong"}}}, nil
		}
	}
	return p.receiver.Invoke(ctx, r)
}

func servePlatform(l net.Listener) {
	address := "http://" + l.Addr().String()
	var options []grpc.ServerOption
	if len(os.Args) == 3 {
		creds, err := credentials.NewServerTLSFromFile(os.Args[1], os.Args[2])
		if err != nil {
			log.Fatal(err)
		}
		options = append(options, grpc.Creds(creds))
		address = fmt.Sprintf("https://localhost:%d", l.Addr().(*net.TCPAddr).Port)
	}
	server := grpc.NewServer(options...)
	pb.RegisterHookServiceServer(server, &platform{stored: make(map[string]*pb.InvokeRequest), attempts: make(map[string]int)})
	fmt.Println(address)
	log.Fatal(server.Serve(l))
}

package main

import (
	"context"
	"fmt"
	"log"
	"net"
	"os"

	pb "example.org/interop/maxloreserver/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type receiver struct {
	pb.UnimplementedHookServiceServer
}

func (receiver) Discover(_ context.Context, req *pb.DiscoverRequest) (*pb.DiscoverResponse, error) {
	if len(req.SupportedVersions) != 1 || req.SupportedVersions[0] != 1 {
		return nil, status.Error(codes.FailedPrecondition, "unsupported version")
	}
	return &pb.DiscoverResponse{SelectedVersion: 1, Capabilities: req.Capabilities}, nil
}

func (receiver) Invoke(_ context.Context, req *pb.InvokeRequest) (*pb.InvokeResponse, error) {
	out := &pb.InvokeResponse{}
	switch req.Phase {
	case pb.Phase_PHASE_PRE:
		out.Result = &pb.InvokeResponse_Pre{Pre: &pb.PreResult{Decision: pb.Decision_DECISION_ALLOW}}
	case pb.Phase_PHASE_POST:
		out.Result = &pb.InvokeResponse_Post{Post: &pb.PostResult{EventId: req.GetEventId()}}
	case pb.Phase_PHASE_RESPONSE:
		out.Result = &pb.InvokeResponse_Response{Response: &pb.ResponseResult{Message: "ok"}}
	default:
		return nil, status.Error(codes.InvalidArgument, "invalid phase")
	}
	return out, nil
}

func main() {
	addr := os.Getenv("TEST_LISTEN_ADDRESS")
	if addr == "" {
		addr = "127.0.0.1:0"
	}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		log.Fatal(err)
	}
	if len(os.Args) == 3 || (len(os.Args) == 2 && os.Args[1] == "--h2c") {
		servePlatform(listener)
		return
	}
	server := grpc.NewServer()
	pb.RegisterHookServiceServer(server, receiver{})
	fmt.Println("http://" + listener.Addr().String())
	log.Fatal(server.Serve(listener))
}

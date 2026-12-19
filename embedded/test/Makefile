CC ?= cc
CFLAGS ?= -std=c11 -O2 -g -Wall -Wextra -Werror
PROTO_INC = -I../components/cooler_proto/include
CONTROL_INC = -I../components/cooler_control/include

PROTO_SRCS = test_proto.c ../components/cooler_proto/cooler_proto.c
PROTO_HDRS = ../components/cooler_proto/include/cooler_proto.h
CONTROL_SRCS = test_control.c ../components/cooler_control/cooler_control.c \
               ../components/cooler_proto/cooler_proto.c
CONTROL_HDRS = ../components/cooler_control/include/cooler_control.h $(PROTO_HDRS)

all: run

test_proto: $(PROTO_SRCS) $(PROTO_HDRS)
	$(CC) $(PROTO_INC) $(CFLAGS) $(PROTO_SRCS) -o $@

test_control: $(CONTROL_SRCS) $(CONTROL_HDRS)
	$(CC) $(CONTROL_INC) $(PROTO_INC) $(CFLAGS) $(CONTROL_SRCS) -lm -o $@

node_sim: node_sim.c ../components/cooler_control/cooler_control.c \
          ../components/cooler_proto/cooler_proto.c $(CONTROL_HDRS)
	$(CC) $(CONTROL_INC) $(PROTO_INC) $(CFLAGS) -D_XOPEN_SOURCE=600 -D_DEFAULT_SOURCE \
		node_sim.c ../components/cooler_control/cooler_control.c \
		../components/cooler_proto/cooler_proto.c -lm -o $@

run: test_proto test_control
	./test_proto
	./test_control

clean:
	rm -f test_proto test_control node_sim

.PHONY: all run clean

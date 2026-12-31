build/main.o: main.c
	mkdir -p build
	arm-none-eabi-gcc -mcpu=cortex-m4 -mthumb -Os -ffreestanding -fstack-usage -fcallgraph-info=su -c main.c -o $@

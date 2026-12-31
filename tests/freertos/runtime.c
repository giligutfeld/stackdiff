// Runs every task of create.c in turn, switches away from it at every depth, and prints how much of
// its stack was used, as FreeRTOS's own high-water mark would tell.
#include "FreeRTOS.h"
#include "host.h"
#include "task.h"

extern unsigned _stack_top;
void SVC(void), PENDSV(void), SYSTICK(void);
extern const unsigned tasks;
TaskHandle_t create(unsigned task, unsigned char **stack, unsigned *size);
extern void (*const all_tests[])(void);
volatile unsigned interrupts, hits, go;
static volatile unsigned longest;  // time between two interrupts
#define TIMER ((volatile unsigned *)TIMER_BASE)

static void Timer(void) {
  static unsigned random = 1;
  random = random * 1103515245 + 12345;
  TIMER[3] = 1;                             // clear
  TIMER[1] = TIMER[2] = 60 + random / 65536 % longest;  // longer than a switch, or the task never runs
  interrupts++;
  portYIELD();
}

static void number(char *text, unsigned value) {
  for (int i = 7; i >= 0; i--, value /= 10) text[i] = '0' + value % 10;
}

// The tests need each other, so all of them run in every round, but only one as a task of its own.
static void control(void *unused) {
  *(volatile unsigned *)0xE000E100 = 1 << TIMER_IRQ;
  for (unsigned i = 0; i < tasks; i++) {
    unsigned char *stack;
    unsigned size, unused_bytes = 0;
    hits = failed = 0;
    TaskHandle_t task = create(i, &stack, &size);
    for (unsigned round = 0; round < 4 || (round < 28 && hits < 2000); round++) {
      for (unsigned test = 0; test < tasks; test++) {
        if (test != i) {
          all_tests[test]();
          continue;
        }
        longest = 10 << round % 7;
        go = 1;
        TIMER[1] = TIMER[2] = 60 + longest;
        TIMER[0] = 9;
        while (go) vTaskDelay(1);
        TIMER[0] = 0;
      }
    }
    vTaskSuspend(task);
    while (stack[unused_bytes] == 0xA5) unused_bytes++;
    char line[] = "00000000 00000000 x\n";
    number(line, size);
    number(line + 9, size - unused_bytes);
    line[18] = failed ? 'F' : hits ? 'k' : 'n';
    semi(4, line);
  }
  stop("ok\n");
}

static void Fault(void) { stop("crash\n"); }

static void Reset(void) {
  static StackType_t stack[20000];
  static StaticTask_t block;
  xTaskCreateStatic(control, "control", 20000, 0, 3, stack, &block);
  vTaskStartScheduler();
  stop("not started\n");
}

__attribute__((section(".vectors"), used)) static void *const vectors[16 + 32] = {
    [0] = &_stack_top, Reset, Fault, Fault, Fault, Fault, Fault,
    [11] = SVC, [14] = PENDSV, SYSTICK, [16 + TIMER_IRQ] = Timer};

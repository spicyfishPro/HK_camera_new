/* Synthetic native camera used by the Mac tests. No SDK headers, files or hardware. */
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

typedef uint32_t u32;
typedef unsigned char byte;
typedef struct { u32 count; void *devices[256]; } DeviceList;
typedef struct { byte *data; byte info[264]; byte reserved[64]; } Frame;

static byte usb[636], gige[636], pixels[40];
static void *selected;
static bool ready, opened, grabbing, borrowed, enabled;
static int64_t number;
static u32 choice, returned;
static float exposure;

/* Fixed byte offsets independent of the Python declaration. */
#define PUT(buf, offset, type, value) memcpy((buf) + (offset), &(type){value}, sizeof(type))
#define CHECK(condition) do { if (!(condition)) return 0x80000004; } while (0)
#define CONNECTED(h) CHECK(ready && opened && (h) == selected)

int MV_CC_Initialize(void) {
    CHECK(!ready);
    ready = true;
    PUT(usb, 12, u32, 4);
    strcpy((char *)usb + 32 + 140, "Test USB");
    strcpy((char *)usb + 32 + 332, "Synthetic");
    strcpy((char *)usb + 32 + 396, "USB-123");
    PUT(gige, 12, u32, 1);
    PUT(gige, 32 + 8, u32, 0xc0000201);
    strcpy((char *)gige + 32 + 52, "Test GigE");
    strcpy((char *)gige + 32 + 20, "Synthetic");
    strcpy((char *)gige + 32 + 164, "NET-456");
    return 0;
}
int MV_CC_Finalize(void) {
    CHECK(ready && !selected && !opened && !grabbing && !borrowed);
    ready = false;
    return 0;
}
u32 MV_CC_GetSDKVersion(void) { return 0x04070000; }
int MV_CC_EnumDevices(u32 mask, DeviceList *out) {
    CHECK(ready && mask == 5);
    out->count = 2;
    out->devices[0] = usb;
    out->devices[1] = gige;
    return 0;
}
int MV_CC_CreateHandle(void **out, void *device) {
    CHECK(ready && !selected && (device == usb || device == gige));
    selected = *out = device;
    return 0;
}
int MV_CC_OpenDevice(void *h, u32 access, uint16_t key) {
    CHECK(!opened && h == selected && access == 1 && key == 0);
    opened = true;
    number = returned = choice = 0;
    return 0;
}
bool MV_CC_IsDeviceConnected(void *h) { return opened && h == selected; }
int MV_CC_CloseDevice(void *h) {
    CONNECTED(h);
    CHECK(!grabbing && !borrowed);
    opened = false;
    return 0;
}
int MV_CC_DestroyHandle(void *h) {
    CHECK(!opened && h == selected);
    selected = NULL;
    return 0;
}
int MV_CC_GetOptimalPacketSize(void *h) { return h == gige ? 8192 : -1; }
int MV_CC_SetGrabStrategy(void *h, u32 strategy) {
    CONNECTED(h);
    CHECK(!grabbing && strategy == 1);
    return 0;
}
int MV_CC_StartGrabbing(void *h) { CONNECTED(h); grabbing = true; return 0; }
int MV_CC_StopGrabbing(void *h) { CONNECTED(h); CHECK(!borrowed); grabbing = false; return 0; }
int MV_CC_ClearImageBuffer(void *h) { CONNECTED(h); CHECK(grabbing); return 0; }
int MV_CC_GetImageBuffer(void *h, Frame *out, u32 timeout) {
    CONNECTED(h);
    CHECK(grabbing && !borrowed && timeout);
    borrowed = true;
    for (int i = 0; i < 40; ++i) pixels[i] = i;
    out->data = pixels;
    /* 4 x 3 packed RGB with extra bytes, using the extended dimensions and frame length. */
    PUT(out->info, 8, int64_t, 0x02180014);
    PUT(out->info, 16, u32, 123 + returned);
    PUT(out->info, 20, u32, 3);
    PUT(out->info, 24, u32, 1);
    PUT(out->info, 32, int64_t, 12345678901LL);
    PUT(out->info, 56, float, 2.5f);
    PUT(out->info, 60, float, exposure);
    PUT(out->info, 120, u32, 4);
    PUT(out->info, 124, u32, 3);
    PUT(out->info, 128, uint64_t, timeout == 1 ? 35 : 40);
    return 0;
}
int MV_CC_FreeImageBuffer(void *h, Frame *out) {
    CONNECTED(h);
    CHECK(borrowed && out->data == pixels);
    memset(pixels, 0, sizeof pixels);
    memset(out, 0, sizeof *out);
    borrowed = false;
    ++returned;
    return 0;
}
int MV_CC_GetIntValueEx(void *h, const char *key, int64_t *out) {
    CONNECTED(h);
    out[0] = strcmp(key, "PayloadSize") == 0 ? 40 : number;
    out[1] = INT64_MAX;
    out[2] = -1;
    return 0;
}
int MV_CC_SetIntValueEx(void *h, const char *key, int64_t value) {
    CONNECTED(h);
    CHECK(strcmp(key, "GevSCPSPacketSize") == 0 || strcmp(key, "TestInt") == 0);
    number = value;
    return 0;
}
int MV_CC_GetFloatValue(void *h, const char *key, float *out) {
    CONNECTED(h);
    CHECK(strcmp(key, "ExposureTime") == 0);
    out[0] = exposure;
    out[1] = 65000;
    out[2] = 0.5;
    return 0;
}
int MV_CC_SetFloatValue(void *h, const char *key, float value) {
    CONNECTED(h);
    CHECK(strcmp(key, "ExposureTime") == 0);
    exposure = value;
    return 0;
}
int MV_CC_GetEnumValue(void *h, const char *key, u32 *out) {
    CONNECTED(h);
    CHECK(strcmp(key, "Mode") == 0);
    *out = choice;
    return 0;
}
int MV_CC_SetEnumValue(void *h, const char *key, u32 value) {
    CONNECTED(h);
    CHECK(strcmp(key, "TriggerMode") == 0 || strcmp(key, "Mode") == 0);
    choice = value;
    return 0;
}
int MV_CC_SetEnumValueByString(void *h, const char *key, const char *name) {
    CONNECTED(h);
    CHECK(strcmp(key, "Mode") == 0 && strcmp(name, "Continuous") == 0);
    choice = 2;
    return 0;
}
int MV_CC_GetBoolValue(void *h, const char *key, bool *out) {
    CONNECTED(h);
    CHECK(strcmp(key, "Enabled") == 0);
    *out = enabled;
    return 0;
}
int MV_CC_SetBoolValue(void *h, const char *key, bool value) {
    CONNECTED(h);
    CHECK(strcmp(key, "Enabled") == 0);
    enabled = value;
    return 0;
}

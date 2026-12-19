set(srcs "cooler_hal.c" "cooler_hal_pwm.c" "cooler_hal_ntc.c")
set(reqs esp_driver_ledc esp_driver_gpio esp_adc esp_timer)

if(IDF_TARGET STREQUAL "esp32s3")
    list(APPEND srcs "cooler_hal_tach_pcnt.c")
    list(APPEND reqs esp_driver_pcnt)
else()
    list(APPEND srcs "cooler_hal_tach_isr.c")
endif()

if(CONFIG_COOLER_BENCH_SELFTEST)
    list(APPEND srcs "cooler_hal_bench.c")
endif()

idf_component_register(SRCS ${srcs}
                       INCLUDE_DIRS "include"
                       PRIV_INCLUDE_DIRS "private"
                       REQUIRES ${reqs})

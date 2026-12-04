<template>
  <TextInput
    :label="field[1]"
    :type="field[2]"
    autocomplete="off"
    :placeholder="field[2] === 'password' && S.settings[`${field[0]}_set`] ? 'Saved' : ''"
    :model-value="S.settings[field[0]] ?? ''"
    @update:model-value="(value) => (S.settings[field[0]] = value)"
  />
</template>

<script setup>
import { TextInput } from "frappe-ui";
import { S } from "../connector";

// *field* is [Settings field, label, input type]. A password field starts empty, and leaving it empty keeps the
// saved password.
defineProps({ field: Array });
</script>

#!/usr/bin/env ruby
# frozen_string_literal: true

# Write interscript-maps.json, the JSON projection of
# interscript-maps.yaml, next to it.
#
# The Ruby runtime reads the JSON projection when present: JSON's C
# extension loads for free, while psych (require "yaml") costs ~150 ms
# at require time, the dominant share of a fresh process's cold start.
#
# Run before `gem build` (the Rakefile build task and the release
# workflow do). The generated file is not committed.

require "json"
require "yaml"

root = File.expand_path("..", __dir__)
yaml_path = File.join(root, "interscript-maps.yaml")
json_path = File.join(root, "interscript-maps.json")

data = YAML.safe_load(File.read(yaml_path), aliases: true)
File.write(json_path, "#{JSON.pretty_generate(data)}\n")
puts "wrote #{json_path}"

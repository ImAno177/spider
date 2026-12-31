pragma solidity 0.4.25;
import {Math} from "math/Math.sol";
contract Main { function f(uint a) public pure returns (uint) { return Math.twice(a); } }
